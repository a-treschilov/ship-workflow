"""Derive slice ownership and dependency impact for a whole-repository review."""

from pathlib import Path
from contextlib import ExitStack
import os


def route_findings(review, budget, items, owners, names, repo_scope, *, workflow):
    findings, unresolved = [], []
    seen = set()
    actionable = set(budget.get("repair_finding_ids", []))
    deferred = set(budget.get("deferred_finding_ids", []))
    workflow.require(not actionable & deferred, "Conflicting repo review dispositions")
    for finding in review["findings"]:
        workflow.require(isinstance(finding, dict) and isinstance(finding.get("id"), str)
                         and finding["id"] not in seen and isinstance(finding.get("file"), str), "Invalid repo finding")
        seen.add(finding["id"])
        workflow.require(finding["id"] in actionable | deferred, "Repo review budget omits a finding")
        path = workflow.state.relative_path(finding["file"])
        key = names.key(path)
        source_anchor = key in repo_scope
        candidates = (sorted(identifier for identifier, item in items.items() if workflow.in_scope(path, item["write_scope"], names))
                      if source_anchor else [])
        path_owners = sorted(owners.get(key, [])) if source_anchor else []
        workflow.require(set(path_owners) <= set(candidates), "Finding owner is outside its approved slice")
        if not path_owners and finding["id"] in actionable:
            unresolved.append({"finding_id": finding["id"], "path": path, "candidate_slices": candidates})
        findings.append({"id": finding["id"], "path": path, "anchor": "source" if source_anchor else "run-evidence",
                         "owner_slices": path_owners, "candidate_slices": candidates,
                         "action": "repair" if finding["id"] in actionable else "deferred"})
    workflow.require(seen == actionable | deferred, "Repo review budget contains unknown findings")
    changed = {identifier for row in findings if row["action"] == "repair" for identifier in row["owner_slices"]}
    affected = set(changed)
    while True:
        expanded = affected | {identifier for identifier, item in items.items() if set(item["depends_on"]) & affected}
        if expanded == affected:
            break
        affected = expanded
    return findings, unresolved, sorted(changed), sorted(affected - changed)


def inspect(contract_path, repo, *, workflow):
    """Return a source-bound routing observation without authorizing or editing files."""
    contract = Path(contract_path)
    workflow.require(contract.is_absolute() and contract.name == "contract.json", "Invalid slice repo repair contract")
    value = workflow.contract(str(contract))
    contract_sha = workflow.guarded_sha(contract, value)
    workflow.require(repo in value["repos"] and repo in value.get("slice_schedules", {}), "Repository has no slice schedule")
    events = workflow.history(contract.parent / repo, value)
    workflow.require(events and events[-1][2].get("status") == "needs-fix", "Slice repo repair requires needs-fix")
    workflow.validate_history(str(contract), repo)
    state_path, previous = events[-1][1:]
    budget = workflow.review_budget_status(str(contract), repo)
    workflow.require(budget.get("status") == "valid" and budget.get("state_sha256") == workflow.guarded_sha(state_path, value)
                     and budget.get("source_matches_state") is True, "Slice repo repair budget is stale")
    if budget.get("reserved_passes", 0):
        return {"status": "blocked", "reason": "Existing repository repair reservation needs recovery", "budget": budget}
    if budget.get("exhausted") is not False or budget.get("remaining_passes", 0) <= 0:
        return {"status": "blocked", "reason": "Repository review-fix budget exhausted", "budget": budget}
    schedule_path = value["slice_schedules"][repo]["path"]
    schedule, plan = workflow.checked_slice_schedule(value, repo, schedule_path)
    gate_path, review_path = previous.get("slice_gate_path"), previous.get("review_path")
    workflow.require(isinstance(gate_path, str) and isinstance(review_path, str), "Slice repo review lacks gate or findings")
    gate, review = workflow.guarded_load(gate_path, value), workflow.guarded_load(review_path, value)
    workflow.require(isinstance(gate, dict) and isinstance(gate.get("slices"), dict)
                     and isinstance(review, dict) and isinstance(review.get("findings"), list), "Invalid slice repo review")
    workflow.require(previous.get("artifact_hashes", {}).get(gate_path) == workflow.guarded_sha(gate_path, value)
                     and previous.get("artifact_hashes", {}).get(review_path) == workflow.guarded_sha(review_path, value),
                     "Slice repo review inputs are not sealed")
    gate_sha, review_sha = workflow.guarded_sha(gate_path, value), workflow.guarded_sha(review_path, value)
    items = {item["id"]: item for item in schedule["slices"]}
    workflow.require(set(gate["slices"]) == set(items), "Slice gate does not bind the approved schedule")
    names = workflow.source_names(value, repo)
    accepted, owners = {}, {}
    for identifier, item in items.items():
        history = workflow.history(contract.parent / repo / "slices" / identifier, value)
        workflow.require(history and history[-1][2].get("status") == "accepted", "Slice repo repair needs accepted slices")
        path, event = history[-1][1:]
        digest = workflow.guarded_sha(path, value)
        workflow.require(gate["slices"][identifier] == digest, "Accepted slice differs from the reviewed gate")
        workflow.audit_slice_history(str(contract), repo, identifier, strict=True)
        touched = event.get("touched")
        workflow.require(isinstance(touched, list) and all(workflow.in_scope(p, item["write_scope"], names) for p in touched),
                         "Accepted slice owns an invalid path")
        accepted[identifier] = {"path": str(path), "sha256": digest, "author_agent_id": event["author_agent_id"]}
        for key in names.keys(touched):
            owners.setdefault(key, []).append(identifier)
    findings, unresolved, edited, dependent = route_findings(
        review, budget, items, owners, names, names.keys(previous.get("scope", [])), workflow=workflow)
    selected = set(edited) | set(dependent)
    execution_order = [identifier for group in plan["groups"] for identifier in sorted(group) if identifier in selected]
    workflow.fresh(value, repo, previous["source_manifest"], sorted(set(previous.get("scope", [])) | set(previous.get("source_scope", []))),
                   previous.get("excludes", []))
    after = workflow.history(contract.parent / repo, value)
    workflow.require(after and after[-1][1] == state_path and workflow.guarded_sha(state_path, value) == budget["state_sha256"],
                     "Repo review changed while routing findings")
    workflow.require(workflow.guarded_sha(contract, value) == contract_sha
                     and workflow.guarded_sha(schedule_path, value) == plan["schedule_sha256"]
                     and workflow.guarded_sha(gate_path, value) == gate_sha
                     and workflow.guarded_sha(review_path, value) == review_sha,
                     "Repo review inputs changed while routing findings")
    for identifier, reference in accepted.items():
        history = workflow.history(contract.parent / repo / "slices" / identifier, value)
        workflow.require(history and str(history[-1][1]) == reference["path"]
                         and workflow.guarded_sha(history[-1][1], value) == reference["sha256"],
                         "Accepted slice changed while routing findings")
    workflow.fresh(value, repo, previous["source_manifest"], sorted(set(previous.get("scope", [])) | set(previous.get("source_scope", []))),
                   previous.get("excludes", []))
    return {"status": "ready" if not unresolved else "needs-routing", "run_id": value["run_id"], "repo": repo,
            "contract_path": str(contract), "contract_sha256": contract_sha,
            "state_path": str(state_path), "state_sha256": budget["state_sha256"],
            "review_path": review_path, "review_sha256": review_sha,
            "gate_path": gate_path, "gate_sha256": gate_sha,
            "schedule_path": schedule_path, "schedule_sha256": plan["schedule_sha256"],
            "accepted_slices": accepted, "findings": findings, "unresolved": unresolved,
            "edited_slices": edited, "dependent_slices": dependent, "execution_order": execution_order, "budget": budget}


def publish(contract_path, repo, *, workflow, journal):
    """Publish the exact routing observation once while holding the repository and run locks."""
    contract = Path(contract_path)
    workflow.require(contract.is_absolute() and contract.name == "contract.json", "Invalid slice repo repair contract")
    initial = workflow.contract(str(contract))
    locks = workflow.repo_handoffs.consumer_locks(initial, repo, workflow=workflow, journal=journal)
    operations = workflow.guarded_resolve(contract.parent.absolute(), initial) / "operations"
    deadline = journal.autonomous_deadline(str(contract)) if workflow.guarded_exists(operations / "scheduler-start.json", initial) else None
    workflow.require(deadline is not None or not any(workflow.guarded_exists(operations / name, initial)
                     for name in ("scheduler.lock", "supervisor-config.json")), "Autonomous deadline binding is missing")
    with ExitStack() as stack:
        for descriptor in journal.acquire_repository_locks(locks, deadline=deadline.isoformat() if deadline else None):
            stack.callback(os.close, descriptor)
        with workflow.prepare_run_artifact(str(contract), repo):
            value = workflow.contract(str(contract))
            record = inspect(contract, repo, workflow=workflow)
            if record["status"] == "blocked":
                return record
            directory = workflow.guarded_resolve(contract.parent.absolute(), value) / repo / "review-routing"
            path = directory / (record["state_sha256"] + ".json")
            workflow.guard_path(path, value)
            with workflow.state.open_directory(directory, create=True):
                pass
            try:
                journal.publish(path, record, policy_contract=str(contract))
            except FileExistsError:
                workflow.require(workflow.guarded_load(path, value) == record, "Slice review routing differs from its original")
            workflow.require(inspect(contract, repo, workflow=workflow) == record,
                             "Slice repo review changed during routing publication")
            return {"status": record["status"], "path": str(path), "sha256": workflow.guarded_sha(path, value), "record": record}


def verify_historical(contract_path, repo, path, expected_sha, *, workflow, slice_cache=None):
    """Replay a sealed routing observation against its historical repo and slice states."""
    if slice_cache is None:
        slice_cache = workflow.historical_slice_cache()
    if slice_cache is None:
        slice_cache = {}
    with workflow.historical_gate_boundary(slice_cache):
        return _verify_historical(contract_path, repo, path, expected_sha, workflow=workflow, slice_cache=slice_cache)


def _verify_historical(contract_path, repo, path, expected_sha, *, workflow, slice_cache=None):
    contract, path = Path(contract_path), Path(path)
    workflow.require(contract.is_absolute() and path.is_absolute() and contract.name == "contract.json",
                     "Invalid slice repo routing reference")
    value = workflow.contract(str(contract))
    workflow.require(workflow.guarded_sha(path, value) == expected_sha, "Slice repo routing changed")
    record = workflow.guarded_load(path, value)
    fields = {"status", "run_id", "repo", "contract_path", "contract_sha256", "state_path", "state_sha256",
              "review_path", "review_sha256", "gate_path", "gate_sha256", "schedule_path", "schedule_sha256",
              "accepted_slices", "findings", "unresolved", "edited_slices", "dependent_slices", "execution_order", "budget"}
    workflow.require(isinstance(record, dict) and set(record) == fields and record.get("run_id") == value["run_id"]
                     and record.get("repo") == repo and record.get("contract_path") == str(contract)
                     and record.get("contract_sha256") == workflow.guarded_sha(contract, value), "Invalid slice repo routing")
    directory = workflow.guarded_resolve(contract.parent.absolute(), value) / repo / "review-routing"
    workflow.require(path == directory / (record["state_sha256"] + ".json"), "Invalid slice repo routing location")
    snapshot = workflow.history_snapshot(workflow.guarded_resolve(contract.parent.absolute(), value) / repo, value)
    expected_state = workflow.guarded_resolve(Path(record["state_path"]).absolute(), value)
    matches = [index for index, row in enumerate(snapshot)
               if workflow.guarded_resolve(row[1], value) == expected_state and row[3] == record["state_sha256"]]
    workflow.require(len(matches) == 1, "Slice repo routing state is missing")
    prefix = snapshot[:matches[0] + 1]
    workflow.validate_history_historical(str(contract), repo, prefix)
    previous = prefix[-1][2]
    workflow.require(previous.get("status") == "needs-fix" and previous.get("review_path") == record["review_path"]
                     and previous.get("slice_gate_path") == record["gate_path"], "Slice repo routing predecessor differs")
    workflow.require(previous.get("artifact_hashes", {}).get(record["review_path"]) == record["review_sha256"]
                     and previous.get("artifact_hashes", {}).get(record["gate_path"]) == record["gate_sha256"]
                     and workflow.guarded_sha(record["review_path"], value) == record["review_sha256"]
                     and workflow.guarded_sha(record["gate_path"], value) == record["gate_sha256"],
                     "Slice repo routing review or gate changed")
    schedule_path = value.get("slice_schedules", {}).get(repo, {}).get("path")
    schedule, plan = workflow.checked_slice_schedule(value, repo, schedule_path)
    workflow.require(record["schedule_path"] == schedule_path and record["schedule_sha256"] == plan["schedule_sha256"],
                     "Slice repo routing schedule differs")
    gate, review = workflow.guarded_load(record["gate_path"], value), workflow.guarded_load(record["review_path"], value)
    workflow.require(isinstance(gate, dict) and isinstance(gate.get("slices"), dict)
                     and isinstance(review, dict) and isinstance(review.get("findings"), list), "Invalid historical repo review")
    items = {item["id"]: item for item in schedule["slices"]}
    workflow.require(isinstance(record["accepted_slices"], dict)
                     and set(gate["slices"]) == set(items) == set(record["accepted_slices"]), "Slice routing owners differ")
    names = workflow.source_names(value, repo)
    owners = {}
    for identifier, item in items.items():
        reference = record["accepted_slices"][identifier]
        workflow.require(isinstance(reference, dict) and set(reference) == {"path", "sha256", "author_agent_id"},
                         "Invalid accepted slice reference")
        history = workflow.history(contract.parent / repo / "slices" / identifier, value)
        matched = [row for row in history if str(row[1]) == reference["path"]]
        workflow.require(len(matched) == 1 and matched[0][2].get("status") == "accepted"
                         and workflow.guarded_sha(matched[0][1], value) == reference["sha256"] == gate["slices"][identifier]
                         and matched[0][2].get("author_agent_id") == reference["author_agent_id"],
                         "Historical accepted slice differs")
        audited = workflow.audit_slice_history(str(contract), repo, identifier, strict=True,
                                               upto_state=reference["path"], cache=slice_cache)
        workflow.require(audited["state_sha256"] == reference["sha256"], "Historical slice audit differs")
        touched = matched[0][2].get("touched")
        workflow.require(isinstance(touched, list) and all(workflow.in_scope(p, item["write_scope"], names) for p in touched),
                         "Historical slice owns an invalid path")
        for key in names.keys(touched):
            owners.setdefault(key, []).append(identifier)
    budget = record["budget"]
    workflow.require(isinstance(budget, dict) and budget.get("status") == "valid"
                     and budget.get("state_path") == record["state_path"] and budget.get("state_sha256") == record["state_sha256"]
                     and budget.get("run_id") == value["run_id"] and budget.get("repo") == repo
                     and budget.get("latest_status") == "needs-fix" and budget.get("open_findings") == review["findings"]
                     and budget.get("source_matches_state") is True and budget.get("changed_source_paths") == []
                     and budget.get("exhausted") is False and not budget.get("reserved_passes", 0),
                     "Historical routing budget differs")
    events = [(number, contract.parent / repo / state_path.name, event) for number, state_path, event, _ in prefix]
    lineage = workflow.GateFixLineage(value, repo)
    limit, grants = workflow.review_budget(events, str(contract), value, repo, gate_lineage=lineage)
    used = previous.get("review_fix_count", 0)
    workflow.require(budget.get("limit") == limit and budget.get("used_passes") == used
                     and budget.get("remaining_passes") == max(0, limit - used) and limit > used
                     and budget.get("grants") == grants
                     and budget.get("gate_fix_budget") == lineage.summary(previous.get("gate_fix_count", 0)),
                     "Historical routing budget does not match the reviewed history")
    ids = {item["id"] for item in review["findings"]}
    deferred = set(previous.get("deferred_finding_ids", []))
    workflow.require(deferred <= ids and budget.get("open_finding_ids") == sorted(ids)
                     and budget.get("deferred_finding_ids") == sorted(deferred)
                     and budget.get("repair_finding_ids") == sorted(ids - deferred), "Historical finding budget differs")
    severities = {severity: sum(item.get("severity") == severity for item in review["findings"])
                  for severity in ("Critical", "Warning", "Suggestion")}
    workflow.require(budget.get("findings_by_severity") == severities, "Historical finding severity counts differ")
    findings, unresolved, edited, dependent = route_findings(review, budget, items, owners, names,
                                                              names.keys(previous.get("scope", [])), workflow=workflow)
    selected = set(edited) | set(dependent)
    order = [identifier for group in plan["groups"] for identifier in sorted(group) if identifier in selected]
    workflow.require(record["findings"] == findings and record["unresolved"] == unresolved
                     and record["edited_slices"] == edited and record["dependent_slices"] == dependent
                     and record["execution_order"] == order
                     and record["status"] == ("ready" if not unresolved else "needs-routing"),
                     "Historical slice repo routing differs from the review")
    return record
