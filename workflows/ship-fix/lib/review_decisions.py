"""Validate and audit user decisions on review findings."""

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, NamedTuple


class ReviewDecisionAccess(NamedTuple):
    absolute_file: Any
    bound: Any
    guarded_load: Any
    guarded_resolve: Any
    guarded_sha: Any
    manifest: Any
    prior_lifecycle_event: Any
    require: Any
    run_local_evidence_path: Any
    spec: Any
    state: Any
    timestamp: Any
    validate_review_deferral: Any


def validate_review_deferral(contract_path, value, repo, events, path, final, slice_id=None, *, event_time=None, access):
    """Validate a user's decision against the immediately preceding review state."""
    absolute_file = access.absolute_file
    bound = access.bound
    guarded_load = access.guarded_load
    guarded_sha = access.guarded_sha
    require = access.require
    run_local_evidence_path = access.run_local_evidence_path
    spec = access.spec
    state = access.state
    timestamp = access.timestamp
    require(events and events[-1][2].get("status") == "needs-fix", "Deferral requires needs-fix")
    previous_path, previous = events[-1][1:]
    require(previous.get("review_fix_count", 0) < previous.get("review_fix_limit", 3),
            "Deferral requires remaining review-fix budget")
    path = run_local_evidence_path(path, Path(contract_path).parent, value, "Review deferral")
    decision = guarded_load(path, value)
    bound(value, repo, decision)
    require(decision.get("workflow") == value["workflow"] and decision.get("slice_id") == slice_id,
            "Wrong deferral scope")
    require(decision.get("contract_sha256") == guarded_sha(contract_path, value) and decision.get("approved_by") == "user",
            "Deferral requires user approval and current contract")
    for field in ("approval_question", "user_authorization", "reason"):
        state.text(decision.get(field), "deferral " + field)
    require(timestamp(previous["at"]) <= timestamp(decision.get("approved_at"))
            <= (timestamp(event_time) if event_time else datetime.now(timezone.utc)),
            "Invalid deferral time")
    require(decision.get("previous_state_path") == str(previous_path)
            and decision.get("previous_state_sha256") == guarded_sha(previous_path, value), "Wrong deferral state")
    review_path = absolute_file(previous.get("review_path"), value)
    require(decision.get("review_path") == str(review_path) and decision.get("review_sha256") == guarded_sha(review_path, value)
            and decision.get("review_round") == previous.get("latest_review_round"), "Wrong deferral review")
    require(final["fingerprint"] == previous.get("source_fingerprint") == previous.get("review_fingerprint")
            and decision.get("source_fingerprint") == final["fingerprint"], "Deferral source changed")
    findings = guarded_load(review_path, value)["findings"]
    matches = [item for item in findings if item["id"] == decision.get("finding_id")]
    require(len(matches) == 1 and matches[0].get("severity") == "Suggestion",
            "Deferral requires one open Suggestion")
    for identifier in matches[0]["criterion_ids"]:
        criterion = spec(value, repo, identifier)
        require(criterion.get("mandatory") is False, "Deferral references a mandatory criterion or check")
    require(decision["finding_id"] not in previous.get("deferred_finding_ids", []),
            "Finding already deferred")
    return str(path), decision


def audit_review_deferral(contract_path, value, repo, events, index, slice_id=None, *, access):
    manifest = access.manifest
    guarded_load = access.guarded_load
    guarded_sha = access.guarded_sha
    require = access.require
    state = access.state
    validate_review_deferral = access.validate_review_deferral
    event = events[index][2]
    require(index > 0 and event.get("deferral_applied") is True, "Invalid deferral event")
    previous = events[index - 1][2]
    paths = event.get("review_deferral_paths")
    require(isinstance(paths, list) and len(paths) == len(previous.get("review_deferral_paths", [])) + 1
            and paths[:-1] == previous.get("review_deferral_paths", []), "Invalid deferral history")
    final = manifest(value, repo, event["source_manifest"])
    path, decision = validate_review_deferral(contract_path, value, repo, events[:index], paths[-1], final,
                                               slice_id, event_time=event["at"])
    require(event.get("artifact_hashes", {}).get(path) == guarded_sha(path, value), "Deferral is not sealed")
    ids = sorted([*previous.get("deferred_finding_ids", []), decision["finding_id"]])
    findings = guarded_load(previous["review_path"], value)["findings"]
    require(event.get("deferred_finding_ids") == ids and event.get("review_path") == previous.get("review_path")
            and event.get("review_fingerprint") == previous.get("review_fingerprint")
            and event.get("source_fingerprint") == previous.get("source_fingerprint")
            and event.get("status") == ("reviewed-with-findings" if set(ids) == {f["id"] for f in findings}
                                         else "needs-fix"), "Invalid deferral state")
    for key in ("scope", "source_scope", "baseline_dir", "base_manifest", "touched", "excludes"):
        require(event.get(key) == previous.get(key), "Deferral changed lifecycle context")


def deferral_history(events, value, access):
    absolute_file = access.absolute_file
    guarded_load = access.guarded_load
    current = events[-1][2] if events else {}
    active_paths = set(current.get("review_deferral_paths", []))
    records = []
    for _, _, event in events:
        if not event.get("deferral_applied"):
            continue
        path = event["review_deferral_paths"][-1]
        decision = guarded_load(absolute_file(path, value), value)
        records.append({"finding_id": decision["finding_id"], "reason": decision["reason"],
                        "review_round": decision["review_round"], "decision_path": path,
                        "active": path in active_paths})
    return records


def accept_review_findings(contract_path, value, repo, events, request, final, slice_id=None, *, access):
    absolute_file = access.absolute_file
    bound = access.bound
    guarded_load = access.guarded_load
    guarded_resolve = access.guarded_resolve
    guarded_sha = access.guarded_sha
    prior_lifecycle_event = access.prior_lifecycle_event
    require = access.require
    state = access.state
    timestamp = access.timestamp
    require(len(events) >= 2 and events[-1][2].get("status") == "capped"
            and prior_lifecycle_event(events)[2].get("status") == "needs-fix", "Acceptance requires capped review findings")
    previous, reviewed = events[-1][2], prior_lifecycle_event(events)[2]
    require(previous.get("review_fix_count", 0) >= previous.get("review_fix_limit", 3),
            "Review budget is not exhausted")
    path = absolute_file(request.get("review_acceptance_path"), value)
    require(guarded_resolve(path, value).is_relative_to(guarded_resolve(Path(contract_path).parent, value)),
            "Acceptance must be run-local")
    decision = guarded_load(path, value)
    bound(value, repo, decision)
    require(decision.get("workflow") == value["workflow"] and decision.get("slice_id") == slice_id,
            "Wrong acceptance scope")
    require(decision.get("contract_sha256") == guarded_sha(contract_path, value) and decision.get("approved_by") == "user",
            "Acceptance requires user approval and current contract")
    state.text(decision.get("approval_question"), "approval question")
    state.text(decision.get("user_authorization"), "user authorization")
    require(timestamp(previous["at"]) <= timestamp(decision.get("approved_at")) <= datetime.now(timezone.utc),
            "Invalid acceptance time")
    require(decision.get("previous_state_path") == str(events[-1][1])
            and decision.get("previous_state_sha256") == guarded_sha(events[-1][1], value), "Wrong acceptance state")
    review_path = absolute_file(reviewed.get("review_path"), value)
    require(decision.get("review_path") == str(review_path) and decision.get("review_sha256") == guarded_sha(review_path, value)
            and decision.get("review_round") == reviewed.get("latest_review_round"), "Wrong acceptance review")
    findings = guarded_load(review_path, value)["findings"]
    require(findings and decision.get("finding_ids") == sorted(f["id"] for f in findings),
            "Acceptance finding scope differs")
    require(final["fingerprint"] == previous["source_fingerprint"] == reviewed["review_fingerprint"]
            and decision.get("source_fingerprint") == final["fingerprint"], "Acceptance source changed")
    return str(path)
