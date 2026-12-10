"""Route assessed plan gaps to every contributing slice and affected successor."""

import importlib.util
from contextlib import ExitStack
import os
from pathlib import Path


def load_assessment():
    spec = importlib.util.spec_from_file_location("ship_slice_plan_gap_assessment",
                                                  Path(__file__).with_name("agent_assessment_result.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def effective_at(value, at, *, workflow):
    """Use only additions registered by the time of a historical assessment."""
    records = value.get("_fix_amendments", [])
    effective = [record for record in records if workflow.timestamp(record["at"]) <= workflow.timestamp(at)]
    added_ids = {criterion["id"] for record in records for criterion in record["criteria"]}
    return {**value, "_fix_amendments": effective,
            "criteria": [item for item in value["criteria"] if item["id"] not in added_ids]
                        + [item for record in effective for item in record["criteria"]]}


def route(schedule, plan, criterion_ids, amendment_ids=()):
    """Derive a deterministic execution order from a checked schedule and checker result."""
    if not isinstance(schedule, dict) or not isinstance(plan, dict):
        raise ValueError("Invalid slice plan-gap schedule")
    if (not isinstance(criterion_ids, list) or not criterion_ids
            or any(not isinstance(item, str) or not item for item in criterion_ids)
            or len(set(criterion_ids)) != len(criterion_ids)):
        raise ValueError("Plan-gap criteria must be nonempty and unique")
    slices, groups = schedule.get("slices"), plan.get("groups")
    if not isinstance(slices, list) or not isinstance(groups, list):
        raise ValueError("Invalid slice plan-gap schedule")
    items = {}
    for item in slices:
        if (not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"]
                or item["id"] in items or not isinstance(item.get("contributions"), list)
                or not isinstance(item.get("depends_on"), list)):
            raise ValueError("Invalid slice in plan-gap schedule")
        items[item["id"]] = item
    order, group_index = [], {}
    for index, group in enumerate(groups):
        if not isinstance(group, list) or not group or any(not isinstance(item, str) for item in group):
            raise ValueError("Invalid slice execution group")
        order.extend(sorted(group))
        group_index.update((item, index) for item in group)
    if len(order) != len(set(order)) or set(order) != set(items):
        raise ValueError("Slice execution groups differ from the schedule")
    criterion_slices = {}
    for criterion in criterion_ids:
        contributors = sorted(identifier for identifier, item in items.items()
            if any(isinstance(row, dict) and row.get("criterion_id") == criterion for row in item["contributions"]))
        if not contributors:
            if criterion not in amendment_ids:
                raise ValueError("Assessed criterion has no contributing slice: " + criterion)
            # The frozen schedule cannot name a requirement approved later. Each
            # original author inspects only their own authorized write scope;
            # this assignment makes no claim that any slice implemented it.
            contributors = sorted(items)
        criterion_slices[criterion] = contributors
    for identifier, item in items.items():
        if any(not isinstance(dep, str) or dep not in items for dep in item["depends_on"]):
            raise ValueError("Slice has an unknown dependency")
        if any(group_index[dep] >= group_index[identifier] for dep in item["depends_on"]):
            raise ValueError("Slice execution order violates its dependencies")
    edited = {identifier for contributors in criterion_slices.values() for identifier in contributors}
    affected = set(edited)
    while True:
        expanded = affected | {identifier for identifier, item in items.items() if set(item["depends_on"]) & affected}
        if expanded == affected:
            break
        affected = expanded
    return {"criterion_slices": criterion_slices, "edited_slices": sorted(edited),
            "dependent_slices": sorted(affected - edited),
            "execution_order": [identifier for identifier in order if identifier in affected]}


def inspect(contract_path, repo, assessment_path, *, workflow):
    """Bind an assessed gap and its routing to the current accepted slice histories."""
    contract, assessment_path = Path(contract_path), Path(assessment_path)
    workflow.require(contract.is_absolute() and contract.name == "contract.json" and assessment_path.is_absolute(),
                     "Invalid slice plan-gap inputs")
    value = workflow.contract(str(contract))
    workflow.require(repo in value.get("slice_schedules", {}) and not value.get("from_review"),
                     "Slice plan-gap requires an approved slice schedule")
    policy = value.get("telemetry_policy", {})
    workflow.require(all(policy.get(name) is True for name in
                         ("agent_slice_implementation_required", "agent_checker_required", "agent_plan_gap_required")),
                     "Slice plan-gap requires bound authors, checker and repair policy")
    events = workflow.history(contract.parent / repo, value)
    workflow.require(events and events[-1][2].get("status") == "gates-passed", "Slice plan-gap requires passed gates")
    workflow.validate_history(str(contract), repo)
    state_path, previous = events[-1][1:]
    state_sha = workflow.guarded_sha(state_path, value)
    contract_sha = workflow.guarded_sha(contract, value)
    workflow.guard_path(assessment_path, value)
    gap = workflow.guarded_load(assessment_path, value)
    gap_sha = workflow.guarded_sha(assessment_path, value)
    required = {item["id"] for item in workflow.criteria_for(value, repo)}
    allowed = {item["id"] for item in value["criteria"] if repo in item["repos"]}
    criteria = load_assessment().gaps(gap, required, allowed)
    workflow.require(criteria, "Checker assessment contains no plan gaps")
    workflow.agent_assessment_proof(value, repo, str(assessment_path), gap, workflow.event_manifest(value, repo, previous))
    budget = workflow.review_budget_status(str(contract), repo)
    workflow.require(budget.get("status") == "valid" and budget.get("state_sha256") == state_sha
                     and budget.get("source_matches_state") is True, "Slice plan-gap budget is stale")
    if budget.get("exhausted") is not False or budget.get("remaining_passes", 0) <= 0 or budget.get("reserved_passes", 0):
        return {"status": "blocked", "reason": "Slice plan-gap repair budget is unavailable", "budget": budget}
    schedule_path = value["slice_schedules"][repo]["path"]
    schedule, plan = workflow.checked_slice_schedule(value, repo, schedule_path)
    additions = {criterion["id"] for record in value.get("_fix_amendments", [])
                 if workflow.timestamp(record["at"]) <= workflow.timestamp(previous["at"])
                 for criterion in record["criteria"] if repo in criterion["repos"]}
    routed = route(schedule, plan, criteria, additions)
    gate_path = previous.get("slice_gate_path")
    workflow.require(isinstance(gate_path, str) and previous.get("artifact_hashes", {}).get(gate_path)
                     == workflow.guarded_sha(gate_path, value), "Slice plan-gap gate is not sealed")
    gate = workflow.guarded_load(gate_path, value)
    workflow.require(isinstance(gate, dict) and isinstance(gate.get("slices"), dict), "Invalid slice gate")
    accepted = {}
    for item in schedule["slices"]:
        identifier = item["id"]
        history = workflow.history(contract.parent / repo / "slices" / identifier, value)
        workflow.require(history and history[-1][2].get("status") == "accepted", "Plan-gap slice is not accepted")
        path, event = history[-1][1:]
        digest = workflow.guarded_sha(path, value)
        workflow.require(gate["slices"].get(identifier) == digest and isinstance(event.get("author_agent_id"), str)
                         and event["author_agent_id"].strip(), "Plan-gap slice author or gate changed")
        workflow.audit_slice_history(str(contract), repo, identifier, strict=True)
        accepted[identifier] = {"path": str(path), "sha256": digest, "author_agent_id": event["author_agent_id"]}
    workflow.require(set(gate["slices"]) == set(accepted), "Plan-gap gate differs from the schedule")
    scope = sorted(set(previous.get("scope", [])) | set(previous.get("source_scope", [])))
    workflow.fresh(value, repo, previous["source_manifest"], scope, previous.get("excludes", []))
    workflow.fresh_non_git_inventory(value, repo, previous)
    for identifier, ref in accepted.items():
        history = workflow.history(contract.parent / repo / "slices" / identifier, value)
        workflow.require(history and str(history[-1][1]) == ref["path"]
                         and workflow.guarded_sha(history[-1][1], value) == ref["sha256"],
                         "Accepted slice changed while routing the plan gap")
    workflow.require(workflow.history(contract.parent / repo, value)[-1][1] == state_path
                     and workflow.guarded_sha(state_path, value) == state_sha
                     and workflow.guarded_sha(contract, value) == contract_sha
                     and workflow.guarded_sha(assessment_path, value) == gap_sha
                     and workflow.guarded_sha(schedule_path, value) == plan["schedule_sha256"]
                     and workflow.guarded_sha(gate_path, value) == previous["artifact_hashes"][gate_path],
                     "Slice plan-gap inputs changed while routing")
    workflow.fresh(value, repo, previous["source_manifest"], scope, previous.get("excludes", []))
    workflow.fresh_non_git_inventory(value, repo, previous)
    return {"status": "ready", "run_id": value["run_id"], "repo": repo, "contract_path": str(contract), "contract_sha256": contract_sha,
            "state_path": str(state_path), "state_sha256": state_sha,
            "assessment_path": str(assessment_path), "assessment_sha256": gap_sha, "criterion_ids": criteria,
            "schedule_path": schedule_path, "schedule_sha256": plan["schedule_sha256"],
            "slice_gate_path": gate_path, "slice_gate_sha256": workflow.guarded_sha(gate_path, value),
            "accepted_slices": accepted, "budget": budget, **routed}


def publish(contract_path, repo, assessment_path, *, workflow, journal):
    """Publish the observed routing while holding all affected repository locks."""
    contract = Path(contract_path)
    workflow.require(contract.is_absolute() and contract.name == "contract.json", "Invalid slice plan-gap contract")
    value = workflow.contract(str(contract))
    locks = workflow.repo_handoffs.consumer_locks(value, repo, workflow=workflow, journal=journal)
    operations = workflow.guarded_resolve(contract.parent.absolute(), value) / "operations"
    deadline = journal.autonomous_deadline(str(contract)) if workflow.guarded_exists(operations / "scheduler-start.json", value) else None
    workflow.require(deadline is not None or not any(workflow.guarded_exists(operations / name, value)
                     for name in ("scheduler.lock", "supervisor-config.json")), "Autonomous deadline binding is missing")
    with ExitStack() as stack:
        for descriptor in journal.acquire_repository_locks(locks, deadline=deadline.isoformat() if deadline else None):
            stack.callback(os.close, descriptor)
        with workflow.prepare_run_artifact(str(contract), repo):
            value = workflow.contract(str(contract))
            record = inspect(contract, repo, assessment_path, workflow=workflow)
            if record["status"] == "blocked":
                return record
            directory = workflow.guarded_resolve(contract.parent.absolute(), value) / repo / "plan-gap-routing"
            path = directory / (record["state_sha256"] + "-" + record["assessment_sha256"] + ".json")
            workflow.guard_path(path, value)
            with workflow.state.open_directory(directory, create=True):
                pass
            try:
                journal.publish(path, record, policy_contract=str(contract))
            except FileExistsError:
                workflow.require(workflow.guarded_load(path, value) == record, "Slice plan-gap routing changed")
            workflow.require(inspect(contract, repo, assessment_path, workflow=workflow) == record,
                             "Slice plan-gap inputs changed during publication")
            return {"status": "ready", "path": str(path), "sha256": workflow.guarded_sha(path, value), "record": record}


def verify_historical(contract_path, repo, path, expected_sha, *, workflow, slice_cache=None):
    """Replay a routing record against the exact earlier checker and accepted slices."""
    if slice_cache is None:
        slice_cache = workflow.historical_slice_cache()
    if slice_cache is None:
        slice_cache = {}
    with workflow.historical_gate_boundary(slice_cache):
        return _verify_historical(contract_path, repo, path, expected_sha, workflow=workflow, slice_cache=slice_cache)


def _verify_historical(contract_path, repo, path, expected_sha, *, workflow, slice_cache):
    contract, path = Path(contract_path), Path(path)
    workflow.require(contract.is_absolute() and contract.name == "contract.json" and path.is_absolute(),
                     "Invalid historical slice plan-gap reference")
    value = workflow.contract(str(contract))
    workflow.require(workflow.guarded_sha(path, value) == expected_sha, "Slice plan-gap routing changed")
    policy = value.get("telemetry_policy", {})
    workflow.require(repo in value.get("slice_schedules", {}) and not value.get("from_review")
                     and all(policy.get(name) is True for name in
                             ("agent_slice_implementation_required", "agent_checker_required", "agent_plan_gap_required")),
                     "Historical slice plan-gap policy differs")
    record = workflow.guarded_load(path, value)
    fields = {"status", "run_id", "repo", "contract_path", "contract_sha256", "state_path", "state_sha256",
              "assessment_path", "assessment_sha256", "criterion_ids", "schedule_path", "schedule_sha256",
              "slice_gate_path", "slice_gate_sha256", "accepted_slices", "budget", "criterion_slices",
              "edited_slices", "dependent_slices", "execution_order"}
    workflow.require(isinstance(record, dict) and set(record) == fields and record.get("status") == "ready"
                     and record.get("run_id") == value["run_id"] and record.get("repo") == repo
                     and record.get("contract_path") == str(contract)
                     and record.get("contract_sha256") == workflow.guarded_sha(contract, value),
                     "Invalid historical slice plan-gap routing")
    directory = workflow.guarded_resolve(contract.parent.absolute(), value) / repo / "plan-gap-routing"
    workflow.require(path == directory / (record["state_sha256"] + "-" + record["assessment_sha256"] + ".json"),
                     "Invalid historical slice plan-gap routing location")
    snapshot = workflow.history_snapshot(workflow.guarded_resolve(contract.parent.absolute(), value) / repo, value)
    expected_state = workflow.guarded_resolve(Path(record["state_path"]).absolute(), value)
    matches = [index for index, row in enumerate(snapshot)
               if workflow.guarded_resolve(row[1], value) == expected_state and row[3] == record["state_sha256"]]
    workflow.require(len(matches) == 1, "Slice plan-gap state is missing")
    prefix = snapshot[:matches[0] + 1]
    workflow.validate_history_historical(str(contract), repo, prefix)
    previous = prefix[-1][2]
    value = effective_at(value, previous["at"], workflow=workflow)
    workflow.require(previous.get("status") == "gates-passed" and previous.get("slice_gate_path") == record["slice_gate_path"]
                     and previous.get("artifact_hashes", {}).get(record["slice_gate_path"]) == record["slice_gate_sha256"]
                     and workflow.guarded_sha(record["slice_gate_path"], value) == record["slice_gate_sha256"]
                     and workflow.guarded_sha(record["assessment_path"], value) == record["assessment_sha256"],
                     "Historical plan-gap assessment or gate changed")
    gap = workflow.guarded_load(record["assessment_path"], value)
    required = {item["id"] for item in workflow.criteria_for(value, repo)}
    allowed = {item["id"] for item in value["criteria"] if repo in item["repos"]}
    criteria = load_assessment().gaps(gap, required, allowed)
    workflow.require(criteria and criteria == record["criterion_ids"], "Historical plan-gap criteria changed")
    workflow.historical_agent_assessment_proof(value, repo, record["assessment_path"], gap,
                                               workflow.event_manifest(value, repo, previous), record["state_path"])
    schedule_path = value.get("slice_schedules", {}).get(repo, {}).get("path")
    schedule, plan = workflow.checked_slice_schedule(value, repo, schedule_path)
    workflow.require(record["schedule_path"] == schedule_path and record["schedule_sha256"] == plan["schedule_sha256"],
                     "Historical plan-gap schedule changed")
    gate = workflow.guarded_load(record["slice_gate_path"], value)
    items = {item["id"]: item for item in schedule["slices"]}
    refs = record["accepted_slices"]
    workflow.require(isinstance(gate, dict) and isinstance(gate.get("slices"), dict) and isinstance(refs, dict)
                     and set(gate["slices"]) == set(items) == set(refs), "Historical plan-gap slices differ")
    for identifier, ref in refs.items():
        workflow.require(isinstance(ref, dict) and set(ref) == {"path", "sha256", "author_agent_id"},
                         "Invalid historical plan-gap slice")
        history = workflow.history(contract.parent / repo / "slices" / identifier, value)
        matched = [row for row in history if str(row[1]) == ref["path"]]
        workflow.require(len(matched) == 1 and matched[0][2].get("status") == "accepted"
                         and isinstance(ref.get("author_agent_id"), str) and ref["author_agent_id"].strip()
                         and workflow.guarded_sha(matched[0][1], value) == ref["sha256"] == gate["slices"][identifier]
                         and matched[0][2].get("author_agent_id") == ref["author_agent_id"],
                         "Historical plan-gap slice or author changed")
        audited = workflow.audit_slice_history(str(contract), repo, identifier, strict=True,
                                               upto_state=ref["path"], cache=slice_cache)
        workflow.require(audited["state_sha256"] == ref["sha256"], "Historical plan-gap slice audit changed")
    budget = record["budget"]
    workflow.require(isinstance(budget, dict) and budget.get("status") == "valid"
                     and budget.get("run_id") == value["run_id"] and budget.get("repo") == repo
                     and budget.get("state_path") == record["state_path"] and budget.get("state_sha256") == record["state_sha256"]
                     and budget.get("latest_status") == "gates-passed" and budget.get("source_matches_state") is True
                     and budget.get("changed_source_paths") == [] and budget.get("exhausted") is False
                     and not budget.get("reserved_passes", 0), "Historical plan-gap budget differs")
    events = [(number, contract.parent / repo / state_path.name, event) for number, state_path, event, _ in prefix]
    lineage = workflow.GateFixLineage(value, repo)
    limit, grants = workflow.review_budget(events, str(contract), value, repo, gate_lineage=lineage)
    used = previous.get("review_fix_count", 0)
    workflow.require(budget.get("limit") == limit and budget.get("used_passes") == used and limit > used
                     and budget.get("remaining_passes") == limit - used and budget.get("grants") == grants
                     and budget.get("gate_fix_budget") == lineage.summary(previous.get("gate_fix_count", 0)),
                     "Historical plan-gap budget does not match history")
    additions = {criterion["id"] for amendment in value.get("_fix_amendments", [])
                 if workflow.timestamp(amendment["at"]) <= workflow.timestamp(previous["at"])
                 for criterion in amendment["criteria"] if repo in criterion["repos"]}
    routed = route(schedule, plan, criteria, additions)
    workflow.require(all(record[key] == expected for key, expected in routed.items()), "Historical plan-gap routing changed")
    return record
