"""Validate review and acceptance artifacts."""

from pathlib import Path
import re
from typing import Any, NamedTuple


class ReviewAccess(NamedTuple):
    absolute_file: Any
    agent_review_proof: Any
    bound: Any
    finding_proof: Any
    guarded_load: Any
    guarded_resolve: Any
    guarded_sha: Any
    require: Any
    source_names: Any
    spec: Any
    state: Any
    unique_ids: Any


def review(value, repo, path, final, scope, prior_paths, run_root=None, evidence_seals=None, *, access, proof_source=None):
    absolute_file = access.absolute_file
    bound = access.bound
    finding_proof = access.finding_proof
    guarded_load = access.guarded_load
    guarded_resolve = access.guarded_resolve
    guarded_sha = access.guarded_sha
    require = access.require
    source_names = access.source_names
    spec = access.spec
    state = access.state
    unique_ids = access.unique_ids
    result = guarded_load(absolute_file(path, value), value)
    bound(value, repo, result)
    if value.get("telemetry_policy", {}).get("agent_review_required"):
        require("agent_review_phase_id" in result, "This contract requires an operation-bound reviewer result")
    prior = [guarded_load(absolute_file(p, value), value) for p in prior_paths]
    state.findings(result, repo, result.get("round"), final, prior)
    require(result.get("accepted") is True, "Review was not accepted on stable source")
    coverage = result["coverage"]
    reads, skips = coverage["read"], coverage["skipped"]
    require(all(isinstance(p, str) for p in reads), "Coverage read entries must be paths")
    for entry in skips:
        require(isinstance(entry, dict), "Skipped coverage needs path/reason")
        state.relative_path(entry.get("path"))
        state.text(entry.get("reason"), "skipped coverage reason")
    for p in reads:
        state.relative_path(p)
    covered = reads + [e["path"] for e in skips]
    require(len(set(covered)) == len(covered), "Duplicate review coverage")
    names = source_names(value, repo)
    scope_keys = names.keys(scope)
    require(scope_keys <= names.keys(covered), "Review omits scoped paths")
    passes = coverage.get("mandatory_passes")
    unique_ids(passes, "mandatory passes")
    require(set(value["required_passes"][repo]) <= {p["id"] for p in passes}, "Missing rubric pass")
    for item in passes:
        require(item.get("status") in {"inspected", "not-applicable"}, "Invalid rubric pass")
        state.text(item.get("reason"), "rubric pass reason")
        require(isinstance(item.get("sites"), list), "Rubric pass needs sites")
        if item["status"] == "inspected":
            require(item["sites"], "Inspected pass has no sites")
    sealed = [path]
    if "agent_review_phase_id" in result:
        require(run_root is not None, "Agent review needs a run root")
        sealed += access.agent_review_proof(value, repo, path, result, run_root, final)
    old = {f["id"] for f in prior[-1]["findings"]} if prior else set()
    current = {f["id"] for f in result["findings"]}
    dispositions = result.get("dispositions", [])
    ids = [d.get("id") for d in dispositions]
    require(len(set(ids)) == len(ids) and set(ids) == old - current, "Missing closed-finding adjudication")
    for item in dispositions:
        require(item.get("status") in {"resolved", "dismissed"}, "Invalid finding disposition")
        state.text(item.get("reason"), "finding disposition reason")
        require(item.get("evidence_paths"), "Disposition requires evidence")
        original = next(f for f in prior[-1]["findings"] if f["id"] == item["id"])
        kind = original["verification_kind"] if item["status"] == "resolved" else "static"
        for p in item["evidence_paths"]:
            try:
                sealed += finding_proof(value, repo, p, final, item["id"], kind)
            except ValueError:
                if proof_source is None:
                    raise
                sealed += finding_proof(value, repo, p, proof_source, item["id"], kind)
    for item in result["findings"]:
        require(item.get("verification_kind") in {"static", "empirical"}, "Finding lacks verification kind")
        if names.key(item["file"]) not in scope_keys:
            require(run_root is not None and result.get("finding_path_root") == str(run_root),
                    "Finding must anchor scoped cause or sealed run-local evidence")
            anchor = guarded_resolve(run_root / item["file"], value)
            require(anchor.is_relative_to(run_root) and str(anchor) in (evidence_seals or {}),
                    "Finding evidence anchor must be a previously sealed run-local artifact")
            require(absolute_file(anchor, value) and guarded_sha(anchor, value) == evidence_seals[str(anchor)],
                    "Finding evidence anchor seal mismatch")
            sealed.append(str(anchor))
        for identifier in item["criterion_ids"]:
            spec(value, repo, identifier)
    return result, sealed


class AssessmentAccess(NamedTuple):
    UNSPECIFIED_DELIVERY: Any
    absolute_file: Any
    agent_assessment_proof: Any
    bound: Any
    criteria_for: Any
    guarded_load: Any
    guarded_sha: Any
    history: Any
    manifest: Any
    match_delivery_reference: Any
    proof: Any
    require: Any
    require_independent_checker: Any
    run_local_evidence_path: Any
    spec: Any
    state: Any


def assessment(value, repo, path, final, initial=None, *, delivery=None, access):
    UNSPECIFIED_DELIVERY = access.UNSPECIFIED_DELIVERY
    absolute_file = access.absolute_file
    bound = access.bound
    criteria_for = access.criteria_for
    guarded_load = access.guarded_load
    guarded_sha = access.guarded_sha
    history = access.history
    manifest = access.manifest
    match_delivery_reference = access.match_delivery_reference
    proof = access.proof
    require = access.require
    require_independent_checker = access.require_independent_checker
    run_local_evidence_path = access.run_local_evidence_path
    spec = access.spec
    state = access.state
    result = guarded_load(absolute_file(path, value), value)
    bound(value, repo, result)
    if value.get("telemetry_policy", {}).get("agent_checker_required"):
        require("agent_checker_phase_id" in result, "This contract requires an operation-bound checker assessment")
    checker_paths = []
    if "agent_checker_phase_id" in result:
        checker_paths = access.agent_assessment_proof(value, repo, path, result, final)
    if delivery is not None:
        match_delivery_reference(result, delivery)
    delivered_criteria = {identifier for entry in value.get("deliverables", {}).get(repo, [])
                          for identifier in entry["criterion_ids"]}
    allowed = {"checker"} if value["workflow"] == "ship" else {"checker", "orchestrator"}
    require(result.get("producer") in allowed, "Acceptance cannot be self-certified by implementer")
    require(result.get("requirements_match") is True, "Approved requirements not semantically confirmed")
    required_ids = {criterion["id"] for criterion in criteria_for(value, repo)}
    fix_additions = [addition for addition in value.get("_fix_amendments", [])
                     if required_ids & {criterion["id"] for criterion in addition["criteria"]}]
    if fix_additions:
        require(result.get("producer") == "checker", "Added requirements need an independent checker")
        require(result.get("fix_requirement_amendment_sha256s") == [item["sha256"] for item in fix_additions],
                "Checker assessment does not bind all applicable requirement amendments")
        phase_id = result.get("checker_phase_id")
        require(isinstance(phase_id, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", phase_id),
                "Added requirements need a checker phase")
        root = Path(value["_contract_path"]).parent
        start_path = root / "telemetry" / f"{phase_id}-start.json"
        end_path = root / "telemetry" / f"{phase_id}-end.json"
        start = guarded_load(absolute_file(start_path, value), value)
        end = guarded_load(absolute_file(end_path, value), value)
        operation_bound = value.get("telemetry_policy", {}).get("agent_checker_required") is True
        require(start.get("phase") == end.get("phase") == "checker"
                and start.get("event") == "phase-start" and end.get("event") == "phase-end"
                and end.get("status") == "passed" and end.get("start_sha256") == guarded_sha(start_path, value)
                and start.get("run_id") == end.get("run_id") == value["run_id"]
                and start.get("repo") == end.get("repo") == repo
                and set(result["fix_requirement_amendment_sha256s"]) <= set(start.get("fix_amendment_sha256s", []))
                and (operation_bound or (end.get("checkpoint_path") == str(absolute_file(path, value))
                                         and end.get("checkpoint_sha256") == guarded_sha(path, value)))
                and isinstance(end.get("agent_id"), str) and bool(end["agent_id"].strip()),
                "Checker phase does not bind the assessment")
        require_independent_checker(value, end["agent_id"])
        handoff = start.get("fix_checker_evidence_hashes")
        require(isinstance(handoff, dict), "Checker phase lacks evidence handoff")
        if not operation_bound:
            for row in result.get("criteria", []):
                for evidence_path in row.get("evidence_paths", []):
                    evidence = absolute_file(evidence_path, value)
                    require(handoff.get(str(evidence)) == guarded_sha(evidence, value),
                            "Checker did not inspect the recorded evidence")
        checker_state = start.get("fix_checker_state")
        require(isinstance(checker_state, dict)
                and checker_state.get("source_fingerprint") == final["fingerprint"],
                "Checker inspected a different source")
        checker_state_path = run_local_evidence_path(checker_state.get("path"), root, value, "Checker state")
        require(checker_state_path.parent == root / repo
                and guarded_sha(checker_state_path, value) == checker_state.get("sha256")
                and any(candidate == checker_state_path for _, candidate, _ in history(root / repo, value)),
                "Checker state binding changed")
    if value.get("_amendment"):
        require(result.get("amendment_sha256") == value["_amendment"]["sha256"],
                "Checker must independently assess the amended requirement")
    rows = result.get("criteria", [])
    ids = [r.get("criterion_id") for r in rows]
    require(len(set(ids)) == len(ids), "Duplicate acceptance assessments")
    require({c["id"] for c in criteria_for(value, repo)} <= set(ids), "Missing acceptance assessment")
    sealed = [path, *checker_paths] + ([str(start_path), str(end_path), str(checker_state_path)] if fix_additions else [])
    for row in rows:
        spec(value, repo, row["criterion_id"])
        require(row.get("implementation") == "met" and row.get("verification") == "verified",
                "Acceptance criterion not met and verified")
        state.text(row.get("reason"), "acceptance reasoning")
        require(row.get("evidence_paths"), "Missing acceptance proof")
        for p in row["evidence_paths"]:
            if value["workflow"] == "fix" and row["criterion_id"] in value["acceptance"]["criterion_ids"]:
                require(guarded_load(absolute_file(p, value), value).get("scenario")
                        == value["acceptance"]["original_scenario"],
                        "Acceptance check exercised a different original scenario")
            sealed += proof(value, repo, p, final, row["criterion_id"], delivery=(
                delivery if delivery is not None and row["criterion_id"] in delivered_criteria else UNSPECIFIED_DELIVERY))
    if value["workflow"] == "fix" and value["acceptance"]["mode"] == "reproduced-bug":
        baseline_path = value["acceptance"].get("before_evidence", {}).get(repo)
        if any(c["id"] in value["acceptance"]["criterion_ids"] for c in criteria_for(value, repo)):
            require(baseline_path, "Reproduced bug needs recorded before failure")
            record = guarded_load(absolute_file(baseline_path, value), value)
            baseline = manifest(value, repo, record["after_manifest"])
            require(initial is not None, "Missing initial source for before failure")
            state.match(baseline, initial)
            require(record.get("scenario") == value["acceptance"]["original_scenario"],
                    "Before check exercised a different scenario")
            scenario_ids = set(value["acceptance"]["criterion_ids"]) & {c["id"] for c in criteria_for(value, repo)}
            for identifier in scenario_ids:
                sealed += proof(value, repo, baseline_path, baseline, identifier, expected_status="failed")
    return sealed
