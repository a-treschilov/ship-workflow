"""Prepare immutable archive bytes without moving the approved plan."""

import hashlib
import importlib.util
from pathlib import Path


def load(name):
    spec = importlib.util.spec_from_file_location("ship_archive_prepare_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


links = load("plan_links")
coverage = load("archive_coverage")


def stage(project, contract, value, certificate_hash, criteria, plan, report_path, record, *, workflow, journal):
    """Prepare one write-once archive candidate after replaying the checker's recorded response.

    The caller must independently verify completion and replay the recorded checker
    operation before calling this function. Neither the live plan nor its indexes
    are modified by preparation.
    """
    project, contract, report_path = Path(project), Path(contract), Path(report_path)
    workflow.require(project.is_absolute() and contract.is_absolute() and report_path.is_absolute(),
                     "Archive preparation requires absolute paths")
    root = contract.parent
    source = Path(value["plan_path"])
    plans = project / "plans"
    done = plans / "done"
    workflow.require(source.is_absolute() and ".." not in source.parts and source.is_relative_to(plans)
                     and not source.is_relative_to(done) and source.suffix.lower() == ".md",
                     "Approved plan must be a Markdown file under the active plans directory")
    destination = done / source.relative_to(plans)
    certificate_path = root / "completion.json"
    for path in (project, plans, source, destination, report_path, certificate_path):
        workflow.guard_path(path, value)
    workflow.require(report_path.parent == root / "archive" and report_path.name.startswith("auto-archive-check-")
                     and isinstance(record, dict) and record.get("run_id") == value["run_id"]
                     and isinstance(record.get("result"), dict) and record["result"].get("status") == "ready"
                     and record.get("verified_criteria") == sorted(criteria)
                     and workflow.guarded_load(workflow.absolute_file(report_path, value), value) == record,
                     "Archive preparation requires a completed whole-plan review")
    seals = record.get("artifact_hashes")
    workflow.require(isinstance(seals, dict) and seals.get(str(contract)) == workflow.guarded_sha(contract, value)
                     and seals.get(str(certificate_path)) == certificate_hash
                     and seals.get(value["approved_snapshot"]) == value["plan_sha256"],
                     "Whole-plan review lacks sealed inputs")
    workflow.check_seals(seals, value)
    source_bytes = workflow.state.capture_bytes(workflow.absolute_file(source, value))
    snapshot_bytes = workflow.state.capture_bytes(workflow.absolute_file(value["approved_snapshot"], value))
    workflow.require(source_bytes == snapshot_bytes == plan.encode("utf-8")
                     and hashlib.sha256(source_bytes).hexdigest() == value["plan_sha256"]
                     and workflow.guarded_sha(certificate_path, value) == certificate_hash,
                     "Archive preparation input changed")
    result = coverage.validate(record.get("report"), plan, value["plan_sha256"], certificate_hash, criteria)
    workflow.require(result == record["result"] and result["status"] == "ready",
                     "Whole-plan review does not authorize archival")
    workflow.require(not workflow.guarded_exists(destination, value), "Archive destination already exists")
    prepared = links.rebase(plan, str(source), str(destination)).encode("utf-8")
    preview_hash = hashlib.sha256(prepared).hexdigest()
    renderer = Path(__file__).with_name("plan_links_v1.py")
    workflow.guard_path(renderer, value)
    renderer_hash = hashlib.sha256(workflow.state.capture_bytes(renderer)).hexdigest()
    preview = root / "archive" / ("plan-preview-" + preview_hash + ".md")
    workflow.guard_path(preview, value)
    if not workflow.guarded_exists(preview, value):
        try:
            workflow.state.publish_once(preview, lambda handle: handle.write(prepared), pinned=True, sync=True, mode=0o600)
        except FileExistsError:
            pass
    workflow.require(workflow.guarded_sha(preview, value) == preview_hash, "Existing archive preview differs")
    report_hash = workflow.guarded_sha(report_path, value)
    workflow.require(workflow.guarded_load(workflow.absolute_file(report_path, value), value) == record
                     and workflow.guarded_sha(report_path, value) == report_hash,
                     "Whole-plan review changed during archive preparation")
    intent = {"schema_version": 1, "run_id": value["run_id"], "contract_path": str(contract),
              "renderer": "markdown-v1", "renderer_sha256": renderer_hash,
              "contract_sha256": workflow.guarded_sha(contract, value), "source_path": str(source),
              "source_sha256": value["plan_sha256"], "destination_path": str(destination),
              "preview_path": str(preview), "preview_sha256": preview_hash,
              "certificate_path": str(certificate_path), "certificate_sha256": certificate_hash,
              "coverage_path": str(report_path), "coverage_sha256": report_hash}
    intent_path = root / "archive" / ("preparation-" + workflow.state.digest(intent) + ".json")
    workflow.guard_path(intent_path, value)
    if not workflow.guarded_exists(intent_path, value):
        try:
            journal.publish(intent_path, intent, policy_contract=str(contract))
        except FileExistsError:
            pass
    existing, _ = journal.read(intent_path)
    workflow.check_seals(seals, value)
    workflow.require(existing == intent and workflow.guarded_sha(source, value) == value["plan_sha256"]
                     and workflow.guarded_sha(preview, value) == preview_hash
                     and workflow.guarded_sha(report_path, value) == report_hash
                     and workflow.guarded_sha(certificate_path, value) == certificate_hash
                     and not workflow.guarded_exists(destination, value), "Archive preparation changed during publication")
    return {"preparation_path": str(intent_path), "preview_path": str(preview), "destination_path": str(destination)}
