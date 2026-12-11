"""Validate an independent checker's mapping of a whole plan to accepted work."""

import hashlib
import re
from pathlib import Path


def certified_criteria(contract_path, value, certificate, *, workflow):
    """Revalidate the certificate's actual accepted criteria against current source."""
    contract = Path(contract_path)
    root = contract.parent
    seals = certificate.get("artifact_hashes") if isinstance(certificate, dict) else None
    repos = certificate.get("repos") if isinstance(certificate, dict) else None
    workflow.require(isinstance(seals, dict) and isinstance(repos, dict)
                     and certificate.get("schema_version") == 2 and certificate.get("status") == "completed"
                     and certificate.get("run_id") == value["run_id"]
                     and certificate.get("workflow") == "ship" and value.get("workflow") == "ship"
                     and set(repos) == set(value["repos"])
                     and seals.get(str(contract)) == workflow.guarded_sha(contract, value),
                     "Invalid whole-plan completion certificate")
    owners = {}
    accepted = {}
    for repo in value["repos"]:
        criteria = workflow.criteria_for(value, repo)
        for criterion in criteria:
            owners.setdefault(criterion["id"], set()).add(repo)
        events = workflow.history(root / repo, value)
        workflow.require(events and events[-1][2].get("status") == "verified", "Certificate repo is not verified")
        path, latest = events[-1][1:]
        audit = workflow.validate_history(str(contract), repo)
        digest = workflow.guarded_sha(path, value)
        entry = repos[repo]
        workflow.require(isinstance(entry, dict) and entry.get("state_path") == str(path)
                         and audit.get("state_sha256") == digest == seals.get(str(path))
                         and all(seals.get(name) == digest for name, digest in latest.get("artifact_hashes", {}).items()),
                         "Whole-plan certificate does not bind repository history")
        scope = sorted(set(latest.get("scope", [])) | set(latest.get("source_scope", [])))
        final = workflow.fresh(value, repo, latest["source_manifest"], scope, latest.get("excludes", []))
        workflow.require(entry.get("source_fingerprint") == final.get("fingerprint"),
                         "Whole-plan certificate source is stale")
        delivery, delivery_paths = workflow.deliverable_binding(value, repo, latest.get("deliverable_manifest_path"))
        assessment_path = latest.get("assessment_path")
        initial = workflow.manifest(value, repo, latest["initial_manifest"])
        paths = delivery_paths + workflow.assessment(value, repo, assessment_path, final, initial, delivery=delivery)
        workflow.require(all(seals.get(str(path)) == workflow.guarded_sha(path, value) for path in paths),
                         "Whole-plan acceptance evidence is not sealed in the certificate")
        assessment = workflow.guarded_load(workflow.absolute_file(assessment_path, value), value)
        for row in assessment["criteria"]:
            if row.get("implementation") == "met" and row.get("verification") == "verified" and row.get("evidence_paths"):
                accepted.setdefault(row["criterion_id"], set()).add(repo)
    return frozenset(identifier for identifier, repositories in owners.items()
                     if repositories and repositories <= accepted.get(identifier, set()))


def validate(report, plan, plan_sha256, certificate_sha256, verified_criteria):
    """Reject unsupported claims before a plan can be considered for archival.

    The checker attests that its inventory covers the whole plan. The caller must
    bind that attestation to an independent recorded operation and supply only
    criteria whose acceptance evidence has been independently revalidated.
    """
    common = {"schema_version", "plan_sha256", "certificate_sha256", "whole_plan_inspected", "requirements"}
    if not isinstance(report, dict) or type(report.get("schema_version")) is not int:
        raise ValueError("Invalid whole-plan coverage report")
    version = report["schema_version"]
    if (version not in {1, 2} or set(report) != (common | ({"selected_scope_inspected"} if version == 2 else set()))
            or (version == 2 and report["selected_scope_inspected"] is not True)):
        raise ValueError("Invalid whole-plan coverage report")
    if (not isinstance(plan, str) or not isinstance(plan_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", plan_sha256)
            or not isinstance(certificate_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", certificate_sha256)
            or report["plan_sha256"] != plan_sha256 or report["certificate_sha256"] != certificate_sha256
            or hashlib.sha256(plan.encode("utf-8")).hexdigest() != plan_sha256
            or report["whole_plan_inspected"] is not True):
        raise ValueError("Whole-plan coverage is not bound to the approved plan and completion")
    rows = report["requirements"]
    if not isinstance(rows, list) or not rows or not isinstance(verified_criteria, (set, frozenset)):
        raise ValueError("Whole-plan coverage requires a requirement inventory")
    seen = set()
    for row in rows:
        expected = {"excerpt", "status", "criterion_ids", "reason"} | ({"selected"} if version == 2 else set())
        if not isinstance(row, dict) or set(row) != expected or (version == 2 and type(row["selected"]) is not bool):
            raise ValueError("Invalid whole-plan requirement")
        excerpt, status, criteria, reason = (row[key] for key in ("excerpt", "status", "criterion_ids", "reason"))
        if (not isinstance(excerpt, str) or len(excerpt.strip()) < 4 or excerpt not in plan or excerpt in seen
                or not isinstance(status, str) or status not in {"verified", "pending"}
                or not isinstance(reason, str) or not reason.strip()
                or not isinstance(criteria, list) or any(not isinstance(item, str) or not item for item in criteria)
                or len(criteria) != len(set(criteria))):
            raise ValueError("Invalid or unanchored whole-plan requirement")
        seen.add(excerpt)
        if status == "verified" and (not criteria or not set(criteria) <= verified_criteria):
            raise ValueError("Whole-plan requirement lacks verified criterion evidence")
    pending = [row for row in rows if row["status"] == "pending"]
    if not pending:
        status = "ready"
    elif version == 2 and any(row["selected"] for row in rows) and not any(row["selected"] for row in pending):
        status = "scope-complete"
    else:
        status = "pending"
    return {"status": status, "pending_requirements": [row["excerpt"] for row in pending]}
