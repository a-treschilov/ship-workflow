"""Publish source-bound amendment evidence for the independent checker."""

from pathlib import Path


def location(contract, repo, state_sha):
    if not isinstance(state_sha, str) or len(state_sha) != 64 or any(c not in "0123456789abcdef" for c in state_sha):
        raise ValueError("Invalid amendment evidence state digest")
    return Path(contract).parent / "assessments" / repo / ("amendment-evidence-" + state_sha + ".json")


def validate(contract, value, repo, state_path, record, *, workflow):
    """Revalidate the selected evidence against the exact repository state."""
    state_path = workflow.absolute_file(state_path, value)
    state_sha = workflow.guarded_sha(state_path, value)
    workflow.require(isinstance(record, dict) and set(record) == {
        "schema_version", "run_id", "repo", "state_path", "state_sha256", "evidence"}
        and record.get("schema_version") == 1 and record.get("run_id") == value["run_id"]
        and record.get("repo") == repo and record.get("state_path") == str(state_path)
        and record.get("state_sha256") == state_sha and isinstance(record.get("evidence"), list),
        "Invalid amendment evidence selection")
    history = workflow.history(Path(contract).parent / repo, value)
    workflow.require(history and history[-1][1] == state_path and history[-1][2].get("status") == "gates-passed",
                     "Amendment evidence state changed")
    previous = history[-1][2]
    scope = sorted(set(previous.get("scope", [])) | set(previous.get("source_scope", [])))
    final = workflow.fresh(value, repo, previous["source_manifest"], scope, previous.get("excludes", []))
    available = {criterion["id"] for registration in value.get("_fix_amendments", [])
                 for criterion in registration["criteria"] if criterion.get("kind") == "empirical"
                 and repo in criterion.get("repos", []) and criterion.get("assessment_repo", repo) == repo}
    seen, paths = set(), []
    for item in record["evidence"]:
        workflow.require(isinstance(item, dict) and set(item) == {"criterion_id", "path", "sha256"}
                         and item.get("criterion_id") in available and item["criterion_id"] not in seen,
                         "Invalid amendment evidence entry")
        evidence = workflow.absolute_file(item["path"], value)
        workflow.require(evidence.is_relative_to(Path(contract).parent)
                         and workflow.guarded_sha(evidence, value) == item["sha256"],
                         "Amendment evidence changed")
        evidence_record = workflow.guarded_load(evidence, value)
        status = evidence_record.get("status") if isinstance(evidence_record, dict) else None
        workflow.require(status in {"passed", "failed"}, "Amendment check lacks an observed result")
        workflow.proof(value, repo, str(evidence), final, item["criterion_id"], expected_status=status)
        seen.add(item["criterion_id"])
        paths.append(str(evidence))
    return paths


def publish(contract, value, repo, state_path, evidence, *, workflow, journal):
    """Seal an explicit criterion-to-evidence mapping without replacing prior selections."""
    state_path = workflow.absolute_file(state_path, value)
    workflow.require(isinstance(evidence, dict) and all(isinstance(k, str) and isinstance(v, str)
                     for k, v in evidence.items()), "Invalid amendment evidence mapping")
    state_sha = workflow.guarded_sha(state_path, value)
    record = {"schema_version": 1, "run_id": value["run_id"], "repo": repo, "state_path": str(state_path),
              "state_sha256": state_sha, "evidence": [
                  {"criterion_id": criterion, "path": path, "sha256": workflow.guarded_sha(path, value)}
                  for criterion, path in sorted(evidence.items())]}
    validate(contract, value, repo, state_path, record, workflow=workflow)
    output = location(contract, repo, state_sha)
    workflow.guard_path(output, value)
    with workflow.state.open_directory(output.parent, create=True):
        pass
    try:
        journal.publish(output, record, policy_contract=str(contract))
    except FileExistsError:
        workflow.require(workflow.guarded_load(output, value) == record, "Amendment evidence selection already differs")
    return str(output)
