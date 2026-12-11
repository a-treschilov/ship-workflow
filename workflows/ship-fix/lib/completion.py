"""Validate and publish completion certificates."""

from datetime import datetime, timezone
from pathlib import Path
import stat
from typing import Any, NamedTuple


class CompletionAccess(NamedTuple):
    REVIEW_FIX_BUDGET: Any
    VERSION: Any
    absolute_file: Any
    all_setup_replacements: Any
    assessment: Any
    budget_continuity: Any
    check_event_seals: Any
    check_gate_sources_current: Any
    check_input_status: Any
    check_related_budgets: Any
    check_set: Any
    check_slice_delivery: Any
    confirm_completion_versions: Any
    contract: Any
    deferral_history: Any
    deliverable_binding: Any
    delivery_status: Any
    fresh: Any
    fresh_non_git_inventory: Any
    guarded_entries: Any
    guarded_history: Any
    guarded_load: Any
    guarded_resolve: Any
    guarded_sha: Any
    has_bound_pre_review: Any
    historical_budget_used: Any
    history: Any
    history_snapshot: Any
    manifest: Any
    match_delivery_reference: Any
    recheck_pre_review: Any
    require: Any
    require_run_local: Any
    require_unreserved: Any
    scope_amendment: Any
    seal_files: Any
    state: Any
    validate_history: Any
    validate_repo_handoff_consumption: Any


def complete(contract_path, out, *, access):
    REVIEW_FIX_BUDGET = access.REVIEW_FIX_BUDGET
    VERSION = access.VERSION
    absolute_file = access.absolute_file
    all_setup_replacements = access.all_setup_replacements
    assessment = access.assessment
    budget_continuity = access.budget_continuity
    check_event_seals = access.check_event_seals
    check_gate_sources_current = access.check_gate_sources_current
    check_input_status = access.check_input_status
    check_related_budgets = access.check_related_budgets
    check_set = access.check_set
    check_slice_delivery = access.check_slice_delivery
    confirm_completion_versions = access.confirm_completion_versions
    contract = access.contract
    deferral_history = access.deferral_history
    deliverable_binding = access.deliverable_binding
    delivery_status = access.delivery_status
    fresh = access.fresh
    guarded_entries = access.guarded_entries
    guarded_history = access.guarded_history
    guarded_load = access.guarded_load
    guarded_resolve = access.guarded_resolve
    guarded_sha = access.guarded_sha
    has_bound_pre_review = access.has_bound_pre_review
    historical_budget_used = access.historical_budget_used
    history = access.history
    history_snapshot = access.history_snapshot
    manifest = access.manifest
    match_delivery_reference = access.match_delivery_reference
    recheck_pre_review = access.recheck_pre_review
    require = access.require
    require_run_local = access.require_run_local
    require_unreserved = access.require_unreserved
    scope_amendment = access.scope_amendment
    seal_files = access.seal_files
    state = access.state
    validate_history = access.validate_history
    validate_repo_handoff_consumption = access.validate_repo_handoff_consumption
    value = contract(contract_path)
    REVIEW_FIX_BUDGET = value.get("autonomy", {}).get("review_fix_limit", REVIEW_FIX_BUDGET)
    require_unreserved(value, contract_path)
    root = Path(contract_path).parent
    output = guarded_resolve(Path(out).absolute(), value)
    require(output == guarded_resolve(root / "completion.json", value), "Invalid completion path")
    repos = {}
    lineages = {}
    certified_state_hashes = {}
    snapshots = {}
    paths = [contract_path]
    for applied in value.get("_amendments", []):
        paths.append(applied["path"])
    for repo in value["repos"]:
        check_related_budgets(value, repo, contract_path)
        snapshot = history_snapshot(guarded_resolve(root, value) / repo, value)
        events = [(number, root / repo / path.name, event) for number, path, event, _ in snapshot]
        snapshots[repo] = snapshot
        require(events and events[-1][2]["status"] == "verified", f"Repo not verified: {repo}")
        latest = events[-1][2]
        audit = validate_history(contract_path, repo, lineage_cache=lineages, _snapshot=snapshot)
        require(audit["state_path"] == str(events[-1][1])
                and audit["state_sha256"] == snapshot[-1][3],
                "Completion state changed during history audit")
        certified_state_hashes[repo] = audit["state_sha256"]
        effective_limit, grants = audit["review_fix_limit"], audit["grants"]
        inherited_seals = {}
        for _, _, event in events:
            check_event_seals(value, repo, event, inherited_seals)
            inherited_seals = event.get("artifact_hashes", {})
        if latest.get("scope_amendment_path"):
            scope_amendment(contract_path, value, repo, latest["scope_amendment_path"], events,
                            manifest(value, repo, latest["initial_manifest"]))
        final = fresh(value, repo, latest["source_manifest"],
                      sorted(set(latest["scope"]) | set(latest["source_scope"])), latest["excludes"])
        access.fresh_non_git_inventory(value, repo, latest)
        # Revalidate prior repos after all consumers and checker activity.
        delivery, delivery_paths = deliverable_binding(value, repo, latest.get("deliverable_manifest_path"))
        paths += delivery_paths + recheck_pre_review(value, repo, latest, final, delivery)
        paths += check_slice_delivery(value, repo, latest.get("slice_gate_path"), latest.get("deliverable_manifest_path"))
        if delivery is not None:
            match_delivery_reference(guarded_load(absolute_file(latest["review_path"], value), value), delivery)
        paths += check_set(value, repo, "required_gates", latest["gate_evidence_paths"], final, delivery=delivery)
        paths += assessment(value, repo, latest["assessment_path"], final,
                            manifest(value, repo, latest["initial_manifest"]), delivery=delivery)
        if any(item.get("consumer") == repo for item in value.get("repo_handoffs", [])):
            paths += validate_repo_handoff_consumption(value, repo, latest)
        used = latest.get("review_fix_count", 0)
        grants_total = sum(item["additional_passes"] for item in grants)
        continuity = budget_continuity(value, repo, contract_path)
        carried_over = continuity["used_passes"] if continuity else historical_budget_used(grants)
        budget_summary = {"standard_limit": REVIEW_FIX_BUDGET,
                          "granted_additional_passes": grants_total,
                          "effective_limit": effective_limit, "used_passes": used,
                          "extra_passes_used": max(0, carried_over + used - REVIEW_FIX_BUDGET),
                          "grants": grants}
        if carried_over:
            budget_summary.update({"historical_used_passes": carried_over,
                                   "cumulative_used_passes": carried_over + used})
        if continuity:
            budget_summary.update({"historical_effective_limit": continuity["effective_limit"],
                                   "continuity": continuity})
        open_findings = []
        deferrals = [{**item, "scope": "repo"} for item in deferral_history(events, value)]
        if latest.get("review_path"):
            for finding in guarded_load(absolute_file(latest["review_path"], value), value)["findings"]:
                open_findings.append({**finding, "scope": "repo",
                                      "review_acceptance_path": latest.get("review_acceptance_path")})
        slice_inputs = {}
        slices_root = root / repo / "slices"
        pinned_slices_root = guarded_resolve(root, value) / repo / "slices"
        for name, mode in guarded_entries(pinned_slices_root, value, pinned=True):
            require(not stat.S_ISLNK(mode), "Slice history cannot be a symlink")
            if stat.S_ISDIR(mode):
                directory = slices_root / name
                pinned_directory = pinned_slices_root / name
                slice_events = [(number, directory / path.name, event)
                                for number, path, event in guarded_history(pinned_directory, value, pinned=True)]
                if not slice_events:
                    continue
                slice_latest = slice_events[-1][2]
                if has_bound_pre_review(value, repo) and slice_latest.get("status") == "accepted":
                    inputs = check_input_status(value, repo, slice_latest)
                    require(all(item["status"] == "verified" for item in inputs), "Completion slice check input is stale")
                    if inputs:
                        slice_inputs[directory.name] = inputs
                inherited = {}
                for _, _, event in slice_events:
                    check_event_seals(value, repo, event, inherited)
                    inherited = event.get("artifact_hashes", {})
                if slice_latest.get("review_path"):
                    paths.extend([str(slice_events[-1][1]), *slice_latest.get("artifact_hashes", {})])
                    for finding in guarded_load(absolute_file(slice_latest["review_path"], value), value)["findings"]:
                        open_findings.append({**finding, "scope": "slice/" + directory.name,
                                              "review_acceptance_path": slice_latest.get("review_acceptance_path")})
                deferrals.extend({**item, "scope": "slice/" + directory.name}
                                 for item in deferral_history(slice_events, value))
        repos[repo] = {"source_fingerprint": final["fingerprint"], "state_path": str(events[-1][1]),
                       "review_budget": budget_summary, "open_findings": open_findings,
                       "gate_fix_budget": audit["gate_fix_budget"], "gate_fix_history_sha256": audit["history_sha256"]}
        if deferrals:
            repos[repo]["review_deferrals"] = deferrals
            for finding in open_findings:
                match = next((item for item in deferrals if item["active"] and item["scope"] == finding["scope"]
                              and item["finding_id"] == finding["id"]), None)
                if match:
                    finding["deferral"] = match
        if value.get("deliverables", {}).get(repo):
            deliveries = delivery_status(value, repo, latest, recheck=False)
            require(all(item["status"] == "verified" for item in deliveries), "Completion deliverable is stale")
            repos[repo]["deliverables"] = deliveries
        if value.get("external_stores") or value.get("telemetry_policy", {}).get("local_input_binding_required"):
            inputs = check_input_status(value, repo, latest)
            require(all(item["status"] == "verified" for item in inputs), "Completion check input is stale")
            repos[repo]["check_inputs"] = inputs
            if slice_inputs:
                repos[repo]["slice_check_inputs"] = slice_inputs
        paths += [str(events[-1][1]), *latest["artifact_hashes"]]
    if value.get("telemetry_policy", {}).get("run_local_seals"):
        require_run_local(value, root, paths)
    replacements = all_setup_replacements(value, contract_path, lineage_cache=lineages)
    for replacement in replacements:
        paths.extend([replacement["closure_path"], *replacement["files"]])
    for repo, entry in repos.items():
        access.fresh_non_git_inventory(value, repo, snapshots[repo][-1][2])
        current = history_snapshot(guarded_resolve(root, value) / repo, value)
        require(current == snapshots[repo] and current[-1][3] == certified_state_hashes[repo],
                "Completion state changed during checks")
    check_gate_sources_current(lineages)
    require(all_setup_replacements(value, contract_path, lineage_cache=lineages) == replacements,
            "Setup replacement changed during completion")
    seals = seal_files(paths, value)
    require(all(seals.get(entry["state_path"]) == certified_state_hashes[repo]
                for repo, entry in repos.items()), "Completion state changed during sealing")
    for repo in repos:
        require(history_snapshot(guarded_resolve(root, value) / repo, value) == snapshots[repo],
                "Completion state changed during sealing")
    if value.get("telemetry_policy", {}).get("local_input_binding_required"):
        for repo, summary in repos.items():
            latest = guarded_load(absolute_file(summary["state_path"], value), value)
            inputs = check_input_status(value, repo, latest)
            require(all(item["status"] == "verified" for item in inputs) and inputs == summary.get("check_inputs", []),
                    "Completion check inputs changed during sealing")
    for repo, summary in repos.items():
        if any(item.get("consumer") == repo for item in value.get("repo_handoffs", [])):
            latest = guarded_load(absolute_file(summary["state_path"], value), value)
            handoff_paths = validate_repo_handoff_consumption(value, repo, latest)
            require(all(seals.get(path) == guarded_sha(path, value) for path in handoff_paths),
                    "Completion handoff changed during sealing")
    if value.get("external_stores"):
        confirm_completion_versions(value, repos)
    state.write_once(output, {"schema_version": VERSION, "run_id": value["run_id"],
                          "workflow": value["workflow"], "status": "completed",
                          "amendment": value.get("_amendment"),
                          "amendments": [dict(applied) for applied in value.get("_amendments", [])],
                          "at": datetime.now(timezone.utc).isoformat(), "repos": repos,
                          **({"setup_replacements": replacements} if replacements else {}),
                          "artifact_hashes": seals}, pinned=True)
