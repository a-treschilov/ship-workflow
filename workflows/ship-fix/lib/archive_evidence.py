"""Revalidate immutable checker evidence without reopening the live plan."""

import hashlib
import importlib.util
import json
from pathlib import Path
import re


def load(name):
    spec = importlib.util.spec_from_file_location("ship_archive_evidence_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


archive_review = load("autonomous_archive_review")
index_review = load("autonomous_index_review")
coverage = load("archive_coverage")
selection = load("archive_index_selection")
files = load("archive_indexes")
links_v1 = load("plan_links_v1")
workflow = archive_review.workflow
journal = archive_review.journal
agent = archive_review.phase.agent_operation


def read(path, value):
    workflow.guard_path(path, value)
    return journal.read(Path(path))


def sealed(record, required, value):
    seals = record.get("artifact_hashes") if isinstance(record, dict) else None
    workflow.require(isinstance(seals, dict) and all(seals.get(path) == digest for path, digest in required.items()),
                     "Archive review does not seal its required evidence")
    for path, digest in seals.items():
        workflow.require(isinstance(path, str) and Path(path).is_absolute() and isinstance(digest, str)
                         and re.fullmatch(r"[0-9a-f]{64}", digest), "Invalid archive evidence seal")
        workflow.guard_path(path, value)
        workflow.require(files.pinned_sha(path, state=workflow.state) == digest, "Archive review evidence changed")


def canonical(path, record, value):
    workflow.guard_path(path, value)
    expected = (json.dumps(record, sort_keys=True, ensure_ascii=True) + "\n").encode("utf-8")
    workflow.require(workflow.state.capture_bytes(Path(path)) == expected, "Archive record bytes are not canonical")


def audit_agent(contract, value, record, base, expected_marker, decoder, *, not_before):
    """Replay every recorded attempt and return the final independently produced response."""
    root = Path(contract).parent
    identifier = record.get("phase_id")
    limit = value.get("autonomy", {}).get("technical_retries", 0)
    match = re.fullmatch(re.escape(base) + r"(?:-retry-([1-9][0-9]*))?", identifier or "")
    workflow.require(match is not None, "Invalid archive checker identity")
    count = int(match.group(1) or 0)
    workflow.require(count <= limit and record.get("technical_retries_used") == count
                     and record.get("technical_retries_limit") == limit, "Archive checker retry history differs")
    seals = record.get("artifact_hashes", {})
    final = None
    for number in range(count + 1):
        current = base + ("-retry-" + str(number) if number else "")
        operations = root / "operations"
        start_path, end_path = (root / "telemetry" / (current + suffix) for suffix in ("-start.json", "-end.json"))
        declaration_path = operations / (current + "-dispatch.json")
        start, start_sha = read(start_path, value)
        end, end_sha = read(end_path, value)
        workflow.require(isinstance(start, dict) and isinstance(end, dict) and start.get("event") == "phase-start"
                         and end.get("event") == "phase-end" and start.get("phase") == end.get("phase") == "checker"
                         and start.get("phase_id") == end.get("phase_id") == current
                         and start.get("repo") is None and end.get("repo") is None
                         and start.get("slice_id") is None and end.get("slice_id") is None
                         and all(start.get(key) == end.get(key) == value[key] for key in ("run_id", "workflow"))
                         and end.get("start_sha256") == start_sha and workflow.timestamp(start["at"]) <= workflow.timestamp(end["at"]),
                         "Archive checker phase history is invalid")
        task = agent.load_task(operations, current, check_live_role=False)
        declaration, _ = read(declaration_path, value)
        agent.validate_dispatch(task, declaration, start)
        paths = workflow.agent_operation_seals(str(contract), value, end)
        workflow.require(paths and seals.get(str(start_path)) == start_sha and seals.get(str(end_path)) == end_sha
                         and all(seals.get(path) == end["agent_operation_artifact_hashes"].get(path) for path in paths),
                         "Archive checker attempt is not sealed")
        observed = agent.inspect(operations, current, recorded_end=end)
        if number == count:
            actual = observed.get("agent")
            mode = ("RESULT_MODE=archive-coverage\n" if base.startswith("auto-archive-check-")
                    else "RESULT_MODE=archive-index-selection\n")
            workflow.require(end.get("status") == "passed" and observed.get("status") in {"result", "recovered-result"}
                             and isinstance(actual, dict) and actual.get("status") == "completed"
                             and actual.get("session_id") == end.get("agent_id") and task.get("role") == "plan-checker"
                             and task.get("session_id") is None and isinstance(task.get("prompt"), str)
                             and task["prompt"].startswith(mode)
                             and workflow.timestamp(not_before) <= workflow.timestamp(start["at"])
                             and task["prompt"].splitlines().count(expected_marker) == 1,
                             "Archive checker result differs from its bound task")
            workflow.require_independent_checker(value, actual["session_id"])
            final = decoder(actual.get("result"))
    return final


def verify_artifacts(contract, value, preparation_path, inventory_path, selection_path):
    """Validate complete plan coverage and index classification against sealed operations."""
    contract = Path(contract)
    root, archive = contract.parent, contract.parent / "archive"
    preparation_path, inventory_path, selection_path = map(Path, (preparation_path, inventory_path, selection_path))
    workflow.require(all(path.parent == archive for path in (preparation_path, inventory_path, selection_path)),
                     "Archive evidence must be run-local")
    prepared, prep_sha = read(preparation_path, value)
    inventory, inventory_sha = read(inventory_path, value)
    selected, selected_sha = read(selection_path, value)
    for path, record in ((preparation_path, prepared), (inventory_path, inventory), (selection_path, selected)):
        canonical(path, record, value)
    workflow.require(isinstance(prepared, dict) and isinstance(inventory, dict) and isinstance(selected, dict)
                     and prepared.get("run_id") == inventory.get("run_id") == selected.get("run_id") == value["run_id"]
                     and prepared.get("contract_path") == str(contract)
                     and inventory.get("preparation_path") == str(preparation_path)
                     and inventory.get("preparation_sha256") == prep_sha,
                     "Archive evidence does not share the same preparation")
    cert_path = root / "completion.json"
    cert, cert_sha = read(cert_path, value)
    workflow.require(prepared.get("certificate_path") == str(cert_path) and prepared.get("certificate_sha256") == cert_sha,
                     "Archive preparation certificate changed")
    criteria = coverage.certified_criteria(contract, value, cert, workflow=workflow)
    approved_path = Path(value["approved_snapshot"])
    workflow.guard_path(approved_path, value)
    plan = workflow.state.capture_bytes(approved_path).decode("utf-8")
    source, destination = prepared.get("source_path"), prepared.get("destination_path")
    preview = prepared.get("preview_path")
    workflow.require(prepared.get("renderer") == "markdown-v1" and source == value["plan_path"]
                     and prepared.get("source_sha256") == value["plan_sha256"]
                     and isinstance(destination, str) and Path(destination).is_absolute()
                     and isinstance(preview, str) and Path(preview).parent == archive,
                     "Archive preparation lacks a supported immutable renderer")
    renderer = Path(__file__).with_name("plan_links_v1.py")
    workflow.guard_path(renderer, value)
    workflow.require(files.pinned_sha(renderer, state=workflow.state) == prepared.get("renderer_sha256"),
                     "The original archive renderer is unavailable or changed")
    workflow.guard_path(preview, value)
    rendered = links_v1.rebase(plan, source, destination).encode("utf-8")
    workflow.require(hashlib.sha256(rendered).hexdigest() == prepared.get("preview_sha256")
                     and files.pinned_sha(preview, state=workflow.state) == prepared["preview_sha256"],
                     "Archive plan preview differs from the approved snapshot")
    report_path = Path(prepared["coverage_path"])
    workflow.require(report_path.parent == archive, "Whole-plan review must be run-local")
    report, report_sha = read(report_path, value)
    canonical(report_path, report, value)
    workflow.require(report_sha == prepared.get("coverage_sha256") and isinstance(report, dict)
                     and archive_review.coverage_path(contract, report.get("phase_id"), report) == report_path,
                     "Whole-plan review changed")
    context = archive_review.bound_context(contract, value, cert_sha, criteria)
    response = audit_agent(contract, value, report, "auto-archive-check-" + cert_sha,
                           archive_review.binding_marker(context), archive_review.decode, not_before=cert["at"])
    outcome = coverage.validate(response, plan, value["plan_sha256"], cert_sha, criteria)
    workflow.require(response == report.get("report") and outcome == report.get("result") and outcome["status"] == "ready"
                     and report.get("verified_criteria") == sorted(criteria), "Whole-plan review does not authorize archival")
    required = {str(contract): files.pinned_sha(contract, state=workflow.state), str(cert_path): cert_sha,
                str(approved_path): value["plan_sha256"], str(root / "run.json"): files.pinned_sha(root / "run.json", state=workflow.state)}
    sealed(report, required, value)
    workflow.require(inventory_path.name == "indexes-" + workflow.state.digest(inventory) + ".json",
                     "Archive inventory name changed")
    result = selection.validate(selected.get("report"), inventory, inventory_sha)
    workflow.require(result == selected.get("result") and result["status"] == "ready", "Archive index selection is unresolved")
    identifier = selected.get("phase_id")
    expected_name = ((identifier if isinstance(identifier, str) else "auto-index-review-empty")
                     + "-" + workflow.state.digest(selected) + ".json")
    workflow.require(selection_path.name == expected_name, "Archive index selection name does not bind its content")
    snapshots = index_review.inventory_paths(inventory, contract, value)
    selected_required = {str(contract): required[str(contract)], str(cert_path): cert_sha,
                         str(preparation_path): prep_sha, str(inventory_path): inventory_sha,
                         str(approved_path): value["plan_sha256"], str(report_path): report_sha,
                         preview: prepared["preview_sha256"], **snapshots}
    sealed(selected, selected_required, value)
    if inventory["documents"]:
        expected = index_review.context_for(contract, value, cert_sha, preparation_path, inventory_path, inventory_sha)
        actual = audit_agent(contract, value, selected, "auto-index-review-" + cert_sha,
                             index_review.marker(expected), index_review.decode, not_before=cert["at"])
        workflow.require(actual == selected.get("report"), "Archive index selection differs from the checker response")
    else:
        workflow.require(selected.get("phase_id") is None, "Empty archive inventory has an unexpected checker")
    workflow.require(files.pinned_sha(selection_path, state=workflow.state) == selected_sha,
                     "Archive index selection changed during verification")
    return result
