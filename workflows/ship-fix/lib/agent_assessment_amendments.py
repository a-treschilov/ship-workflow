"""Bind independent checker inputs to the amendments effective at dispatch."""

import importlib.util
from pathlib import Path


def effective(value, repo, *, workflow, at=None):
    """Return applicable, sealed amendments in their recorded order.

    Historical replay supplies the phase start time, so later approvals cannot
    retroactively alter the inputs of an earlier checker operation.
    """
    records = value.get("_fix_amendments", [])
    workflow.require(isinstance(records, list), "Invalid fix amendment records")
    cutoff = workflow.timestamp(at) if at is not None else None
    result = []
    for record in records:
        workflow.require(isinstance(record, dict), "Invalid fix amendment record")
        if cutoff is not None and workflow.timestamp(record["at"]) > cutoff:
            continue
        criteria = record.get("criteria")
        workflow.require(isinstance(criteria, list), "Invalid fix amendment criteria")
        applicable = [item["id"] for item in criteria
                      if repo in item["repos"] and item["mandatory"]
                      and item.get("assessment_repo", repo) == repo]
        if not applicable:
            continue
        path, digest = record["path"], record["sha256"]
        workflow.require(workflow.guarded_sha(path, value) == digest, "Fix amendment changed")
        result.append({"path": path, "sha256": digest, "criterion_ids": applicable})
    return result


def verify_evidence_handoff(assessment, start, returned_static_paths, value, *, workflow):
    """Require pre-existing evidence to be sealed before the checker starts.

    Static observations returned by the checker are instead bound directly to
    its recorded response and independently checked by the operation proof.
    """
    handoff = start.get("fix_checker_evidence_hashes")
    workflow.require(isinstance(handoff, dict), "Checker phase lacks evidence handoff")
    static = set(returned_static_paths)
    for row in assessment.get("criteria", []):
        for path in row.get("evidence_paths", []):
            if path in static:
                continue
            evidence = workflow.absolute_file(path, value)
            workflow.require(handoff.get(str(evidence)) == workflow.guarded_sha(evidence, value),
                             "Checker did not inspect the recorded evidence")


def evidence_candidates(value, previous, *, workflow, contract=None, repo=None, state_path=None):
    """Collect explicitly submitted evidence paths for a checker handoff."""
    paths = []
    for key in ("gate_evidence_paths", "pre_review_evidence_paths"):
        entries = previous.get(key, [])
        workflow.require(isinstance(entries, list), "Invalid submitted evidence paths")
        paths.extend(entries)
    matrix_path = previous.get("matrix_path")
    if matrix_path:
        matrix = workflow.guarded_load(workflow.absolute_file(matrix_path, value), value)
        rows = matrix.get("criteria") if isinstance(matrix, dict) else None
        workflow.require(isinstance(rows, list), "Invalid submitted evidence matrix")
        for row in rows:
            workflow.require(isinstance(row, dict) and isinstance(row.get("evidence_paths"), list),
                             "Invalid submitted evidence matrix row")
            paths.extend(row["evidence_paths"])
    if contract is not None:
        workflow.require(repo is not None and state_path is not None, "Missing amendment evidence state")
        spec = importlib.util.spec_from_file_location("ship_amendment_evidence_selection",
                                                     Path(__file__).with_name("autonomous_amendment_evidence.py"))
        selection = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(selection)
        selection_path = selection.location(contract, repo, workflow.guarded_sha(state_path, value))
        if workflow.guarded_exists(selection_path, value):
            record = workflow.guarded_load(selection_path, value)
            paths.extend(selection.validate(contract, value, repo, state_path, record, workflow=workflow))
    result = []
    for path in paths:
        workflow.require(isinstance(path, str) and path, "Invalid checker evidence path")
        resolved = str(workflow.absolute_file(path, value))
        if resolved not in result:
            result.append(resolved)
    return sorted(result)
