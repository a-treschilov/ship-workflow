"""Reserve one original gate-fix attempt for an attributed integrated failure."""

from contextlib import ExitStack
from datetime import datetime, timezone
import importlib.util
import os
from pathlib import Path


def load(name):
    spec = importlib.util.spec_from_file_location("ship_failed_check_reservation_" + name,
                                                  Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def require_eligible(value, *, workflow):
    workflow.require(value.get("autonomy") is not None and not value.get("from_review")
                     and value.get("telemetry_policy", {}).get("agent_slice_implementation_required") is True,
                     "Failed-check reservation requires autonomous operation-bound slice authors")


def retired_writer(contract, value, repo, start, identifier, *, workflow, journal, agent, live=True):
    """Accept only the existing stage-specific proof of a launch retired before intent."""
    phase, slice_id, action = start.get("phase"), start.get("slice_id"), start.get("action")
    previous = start.get("previous_state_path")
    checkpoint, digest = start.get("integration_checkpoint_path"), start.get("integration_checkpoint_sha256")
    if phase == "implement" and slice_id:
        name, args = "slice_author_preintent", (contract, value, repo, slice_id, identifier)
    elif phase == "implement":
        name, args = "author_preintent_retry", (contract, value, repo, identifier, previous)
    elif phase == "review-fix" and action == "integration-fix" and slice_id and checkpoint and digest:
        saved = workflow.guarded_load(checkpoint, value)
        auth = workflow.guarded_load(saved["authorization_path"], value)
        name = ("slice_plan_gap_preintent" if auth.get("kind") in
                {"autonomous-slice-plan-gap-v1", "autonomous-slice-failed-check-v2"} else "slice_repo_preintent")
        args = (contract, value, repo, slice_id, identifier, checkpoint, digest)
    elif phase == "review-fix" and action == "plan-gap" and not slice_id:
        name, args = "gate_author_preintent", (contract, value, repo, identifier, previous, "plan-gap")
    elif phase == "review-fix" and slice_id:
        name, args = "slice_repair_preintent", (contract, value, repo, slice_id, identifier, previous)
    elif phase == "review-fix":
        name, args = "repair_preintent_retry", (contract, value, repo, identifier, previous)
    elif phase == "gate-fix" and slice_id:
        name, args = "slice_gate_preintent", (contract, value, repo, slice_id, identifier, previous,
                                               start.get("gate_reservation_state_path"))
    elif phase == "gate-fix":
        name, args = "gate_author_preintent", (contract, value, repo, identifier, previous, "gate-fix")
    else:
        return None
    module = load(name)
    if name == "gate_author_preintent":
        marker = module.paths(contract, repo, identifier, args[-1])[0]
    elif name == "repair_preintent_retry":
        marker = module.paths(contract, repo, identifier)[0]
    else:
        marker = module.paths(contract, identifier)[0]
    workflow.guard_path(marker, value)
    if not workflow.guarded_exists(marker, value):
        return None
    return module.validate(*args, workflow=workflow, journal=journal, agent=agent, live=live)


def require_settled_writers(contract, value, repo, *, workflow, journal, agent, expected_hashes=None, as_of=None):
    """Never reserve over an author whose phase has no recorded end boundary."""
    policies, expected = workflow.state.controller_binding.merge(
        contract, workflow.read_policy(value), value.get("_expected_contract_sha256"))
    if policies:
        value = workflow.with_read_policy(value, policies)
    if expected is not None:
        value = {**value, "_expected_contract_sha256": expected}
    if policies:
        source = Path(__file__).with_name("direct_check_boundary.py")
        workflow.guard_path(source, value)
        with load("direct_check_boundary").policy_scope(contract, value, workflow=workflow):
            return _require_settled_writers(contract, value, repo, workflow=workflow, journal=journal, agent=agent,
                                            expected_hashes=expected_hashes, as_of=as_of)
    return _require_settled_writers(contract, value, repo, workflow=workflow, journal=journal, agent=agent,
                                    expected_hashes=expected_hashes, as_of=as_of)


def _require_settled_writers(contract, value, repo, *, workflow, journal, agent, expected_hashes, as_of=None):
    evidence = []
    historical_seals = frozenset(expected_hashes or ()) if as_of is not None else None
    def bind(path, digest):
        if expected_hashes is not None:
            name = str(path)
            workflow.require(expected_hashes.get(name, digest) == digest, "Conflicting settlement evidence hashes")
            expected_hashes[name] = digest
    def read_bound(path):
        return journal.read(workflow.guarded_resolve(path, value))
    operations = contract.parent / "operations"
    workflow.guard_path(operations, value)
    if workflow.guarded_exists(operations, value):
        for name in workflow.guarded_names(operations, value):
            if not name.startswith("direct-check-") or not name.endswith("-start.json"):
                continue
            path = operations / name
            workflow.guard_path(path, value)
            start, start_sha = read_bound(path)
            workflow.require(isinstance(start, dict), "Invalid direct-check boundary")
            if start.get("repo") != repo:
                continue
            if as_of is not None and workflow.timestamp(start.get("at")) > as_of:
                continue
            identifier = start.get("id")
            workflow.require(isinstance(identifier, str) and name == identifier + "-start.json"
                             and start.get("schema_version") == 1 and start.get("run_id") == value["run_id"],
                             "Invalid direct-check boundary")
            bind(path, start_sha)
            end_path = operations / (identifier + "-end.json")
            workflow.guard_path(end_path, value)
            has_end = (workflow.guarded_exists(end_path, value)
                       and (historical_seals is None or str(end_path) in historical_seals))
            origin = start.get("origin")
            if isinstance(origin, dict):
                workflow.require(load("direct_check_boundary").confirmed_exit(
                    contract, value, repo, start, workflow=workflow, journal=journal),
                    "A bound direct check is not settled")
                if has_end:
                    end, end_sha = read_bound(end_path)
                    workflow.require(isinstance(end, dict) and end.get("schema_version") == 1 and end.get("id") == identifier
                                     and end.get("start_sha256") == start_sha
                                     and end.get("status") in {"returned", "returned-error"},
                                     "A direct check has no valid completion boundary")
                    if as_of is not None:
                        workflow.require(workflow.timestamp(end.get("at")) <= as_of, "Direct check ended after reservation")
                    bind(end_path, end_sha)
                    evidence.append(str(end_path))
                outer = start["origin"]["operation_id"]
                is_author = start["origin"].get("kind") == "author"
                process_end_path = operations / (outer + "-process-end.json")
                workflow.guard_path(process_end_path, value)
                process_end, process_end_sha = read_bound(process_end_path)
                process_path = operations / (outer + "-process.json")
                workflow.guard_path(process_path, value)
                process, process_sha = read_bound(process_path)
                workflow.require(isinstance(process_end, dict) and "output_error" not in process_end
                                 and process_end.get("schema_version") == 1 and process_end.get("id") == outer
                                 and isinstance(process, dict) and process.get("schema_version") == 1
                                 and process.get("id") == outer and process_sha == start["origin"].get("process_sha256")
                                 and process_end.get("group") == process.get("group")
                                 and process_end.get("start_sha256") == start["origin"].get("process_sha256"),
                                 "Settled check output is unavailable")
                if as_of is not None:
                    workflow.require(workflow.timestamp(process_end.get("observed_at")) <= as_of,
                                     "Direct check group exited after reservation")
                bind(process_end_path, process_end_sha)
                bind(start["origin"]["process_path"], start["origin"]["process_sha256"])
                for suffix, key in (("-stdout", "stdout_sha256"), ("-stderr", "stderr_sha256")):
                    output = operations / (outer + suffix)
                    workflow.guard_path(output, value)
                    workflow.require(isinstance(process_end.get(key), str)
                                     and workflow.guarded_sha(output, value) == process_end[key],
                                     "Settled check output changed after guardian exit")
                    bind(output, process_end[key])
                suffixes = (("-task.json", "-role.json") if is_author else ("-gate-task.json",)) + (
                    "-intent.json", "-process.json", "-process-end.json", "-stdout", "-stderr")
                bound_paths = [path, *(operations / (outer + suffix) for suffix in suffixes)]
                if is_author:
                    bound_paths.append(contract.parent / "telemetry" / (outer + "-start.json"))
                result_path = operations / (outer + "-result.json")
                if (workflow.guarded_exists(result_path, value)
                        and (historical_seals is None or str(result_path) in historical_seals)):
                    bound_paths.append(result_path)
                if expected_hashes is not None:
                    snapshots = {str(item): workflow.guarded_sha(item, value) for item in bound_paths}
                    workflow.require(snapshots[str(path)] == start_sha
                                     and snapshots[str(process_end_path)] == process_end_sha
                                     and all(snapshots.get(name, digest) == digest
                                             for name, digest in expected_hashes.items())
                                     and load("direct_check_boundary").confirmed_exit(
                                         contract, value, repo, start, workflow=workflow, journal=journal)
                                     and all(workflow.guarded_sha(item, value) == snapshots[str(item)]
                                             for item in bound_paths),
                                     "Settled check evidence changed during validation")
                    for name, digest in snapshots.items():
                        bind(name, digest)
                evidence.extend(str(item) for item in bound_paths)
                continue
            workflow.require(False, "A direct check is not settled: unbound operation requires reconciliation")
    telemetry = contract.parent / "telemetry"
    workflow.guard_path(telemetry, value)
    if not workflow.guarded_exists(telemetry, value):
        return sorted(set(evidence))
    for name in workflow.guarded_names(telemetry, value):
        if not name.endswith("-start.json"):
            continue
        path = telemetry / name
        workflow.guard_path(path, value)
        start, start_sha = read_bound(path)
        if (not isinstance(start, dict) or start.get("event") != "phase-start"
                or start.get("repo") != repo or start.get("phase") not in {"implement", "review-fix", "gate-fix"}):
            continue
        if as_of is not None and workflow.timestamp(start.get("at")) > as_of:
            continue
        identifier = start.get("phase_id")
        workflow.require(isinstance(identifier, str) and name == identifier + "-start.json",
                         "Invalid author phase boundary")
        bind(path, start_sha)
        end_path = telemetry / (identifier + "-end.json")
        workflow.guard_path(end_path, value)
        has_end = (workflow.guarded_exists(end_path, value)
                   and (historical_seals is None or str(end_path) in historical_seals))
        if not has_end:
            retired = retired_writer(contract, value, repo, start, identifier, workflow=workflow, journal=journal,
                                     agent=agent, live=as_of is None)
            if retired:
                if historical_seals is not None:
                    workflow.require(all(str(item) in historical_seals for item in retired),
                                     "Author retirement was not sealed by reservation")
                    marker, _ = read_bound(retired[0])
                    if isinstance(marker, dict) and marker.get("at") is not None:
                        workflow.require(workflow.timestamp(marker["at"]) <= as_of,
                                         "Author retirement occurred after reservation")
                if expected_hashes is not None:
                    snapshots = {str(item): workflow.guarded_sha(item, value) for item in (path, *retired)}
                    workflow.require(snapshots[str(path)] == start_sha
                                     and retired_writer(contract, value, repo, start, identifier,
                                                        workflow=workflow, journal=journal, agent=agent,
                                                        live=as_of is None) == retired
                                     and all(workflow.guarded_sha(item, value) == snapshots[str(item)]
                                             for item in (path, *retired)),
                                     "Retired author evidence changed during validation")
                    for name, digest in snapshots.items():
                        bind(name, digest)
                evidence.extend(retired)
                continue
        workflow.require(has_end, "An author operation is not settled")
        end, end_sha = read_bound(end_path)
        workflow.require(isinstance(end, dict) and end.get("event") == "phase-end"
                         and end.get("phase_id") == identifier and end.get("repo") == repo
                         and end.get("phase") == start["phase"]
                         and end.get("start_sha256") == start_sha,
                         "An author operation has no valid end boundary")
        if as_of is not None:
            workflow.require(workflow.timestamp(end.get("at")) <= as_of, "Author operation ended after reservation")
        bind(end_path, end_sha)
        evidence.extend((str(path), str(end_path)))
        task_path = operations / (identifier + "-task.json")
        workflow.guard_path(task_path, value)
        workflow.require(workflow.guarded_exists(task_path, value),
                         "An author phase without a bound operation cannot prove process exit")
        observed = agent.inspect(contract.parent / "operations", identifier, recorded_end=end,
                                 read_policy=lambda _: workflow.read_policy(value))
        workflow.require(observed.get("status") in {"result", "recovered-result", "process-failed", "invalid-result"}
                         or (observed.get("status") == "incomplete-result"
                             and observed.get("process", {}).get("status") == "exited"),
                         "An author operation is not confirmed complete")
        operation_evidence = workflow.agent_operation_seals(str(contract), value, end)
        workflow.require(operation_evidence, "Settled author operation lacks sealed evidence")
        if expected_hashes is not None:
            hashes = end.get("agent_operation_artifact_hashes", {})
            for name in operation_evidence:
                workflow.require(name in hashes, "Settled author operation is missing a seal")
                bind(name, hashes[name])
        evidence.extend(operation_evidence)
    return sorted(set(evidence))


def pending(contract_path, repo, *, attribution=None):
    """Return the currently reserved attempt after auditing its complete history."""
    attribution = attribution or load("slice_failed_check_attribution")
    workflow = attribution.workflow
    contract = Path(contract_path)
    value = workflow.contract(str(contract))
    events = workflow.history(contract.parent / repo, value)
    if len(events) < 2 or events[-1][2].get("status") in workflow.TERMINAL:
        return None
    reference = next((row[2].get("slice_failed_check_reservation") for row in reversed(events)
                      if row[2].get("slice_failed_check_reservation") is not None), None)
    if not isinstance(reference, dict):
        return None
    workflow.validate_history(str(contract), repo)
    if any(row.get("slice_failed_check_reservation") == reference and row.get("slice_failed_check_recovery_path")
           for _, _, row in events):
        return None
    matches = [path for index, (_, path, row) in enumerate(events)
               if row.get("slice_failed_check_reservation") == reference
               and index and events[index - 1][2].get("slice_failed_check_reservation") != reference]
    workflow.require(len(matches) == 1, "Failed-check reservation history is ambiguous")
    state_path = matches[0]
    auth = load("slice_failed_check_authorization").verify_historical(contract, repo, reference["path"],
                                                                        reference["sha256"], attribution=attribution)
    return {"path": str(state_path), "sha256": workflow.guarded_sha(state_path, value),
            "authorization": auth, "reference": reference}


def verify_historical(contract_path, repo, path, expected_sha, *, attribution=None):
    """Audit the reservation and its history through the reserved event only."""
    attribution = attribution or load("slice_failed_check_attribution")
    workflow = attribution.workflow
    contract, path = Path(contract_path), Path(path)
    value = workflow.contract(str(contract))
    workflow.require(contract.is_absolute() and path.is_absolute()
                     and workflow.guarded_sha(path, value) == expected_sha, "Failed-check reservation changed")
    events = workflow.history(contract.parent / repo, value)
    matches = [index for index, (_, candidate, _) in enumerate(events) if candidate == path]
    workflow.require(len(matches) == 1 and matches[0] > 0, "Failed-check reservation is outside repository history")
    index = matches[0]
    event, previous = events[index][2], events[index - 1][2]
    reference = event.get("slice_failed_check_reservation")
    workflow.require(isinstance(reference, dict) and set(reference) == {"path", "sha256"}
                     and reference != previous.get("slice_failed_check_reservation"),
                     "Repository event is not a failed-check reservation")
    snapshot = [(number, candidate, record, workflow.guarded_sha(candidate, value))
                for number, candidate, record in events[:index + 1]]
    # Replay the reservation prefix against the slice states that existed at
    # its integration gates, rather than recursing into later slice repairs.
    workflow.validate_history_historical(str(contract), repo, snapshot)
    auth = load("slice_failed_check_authorization").verify_historical(contract, repo, reference["path"],
                                                                        reference["sha256"], attribution=attribution)
    return {"path": str(path), "sha256": expected_sha, "authorization": auth, "reference": reference}


def reserve(project, contract_path, repo, attribution_path, attribution_sha, *, attribution=None):
    attribution = attribution or load("slice_failed_check_attribution")
    workflow, journal = attribution.workflow, attribution.journal
    contract = Path(contract_path)
    require_eligible(workflow.contract(str(contract)), workflow=workflow)
    try:
        authorized = load("slice_failed_check_authorization").publish(project, contract, repo, attribution_path,
                                                                       attribution_sha, attribution=attribution)
    except ValueError:
        # A concurrent caller may already have advanced the repository by reserving
        # this exact authorization. Never turn a different failed request into a join.
        value = workflow.contract(str(contract))
        events = workflow.history(contract.parent / repo, value)
        reference = events[-1][2].get("slice_failed_check_reservation") if events else None
        if not isinstance(reference, dict) or set(reference) != {"path", "sha256"}:
            raise
        auth = load("slice_failed_check_authorization").verify_historical(contract, repo, reference["path"],
                                                                            reference["sha256"], attribution=attribution)
        if auth["attribution_path"] != str(attribution_path) or auth["attribution_sha256"] != attribution_sha:
            raise
        workflow.validate_history(str(contract), repo)
        matching = [path for index, (_, path, event) in enumerate(events)
                    if event.get("slice_failed_check_reservation") == reference
                    and (not index or events[index - 1][2].get("slice_failed_check_reservation") != reference)]
        workflow.require(len(matching) == 1, "Failed-check reservation history is ambiguous")
        return {"status": "reserved", "state_path": str(matching[0]), "reservation": reference}
    value = workflow.contract(str(contract))
    locks = workflow.repo_handoffs.consumer_locks(value, repo, workflow=workflow, journal=journal)
    deadline = journal.autonomous_deadline(str(contract))
    with ExitStack() as stack:
        for descriptor in journal.acquire_repository_locks(locks, deadline=deadline.isoformat() if deadline else None):
            stack.callback(os.close, descriptor)
        with workflow.prepare_run_artifact(str(contract), repo), load("failed_check_lock").hold(
                contract, workflow=workflow, deadline=deadline):
            value = workflow.contract(str(contract))
            require_eligible(value, workflow=workflow)
            auth = load("slice_failed_check_authorization").verify_historical(contract, repo, authorized["path"],
                                                                                authorized["sha256"], attribution=attribution)
            events = workflow.history(contract.parent / repo, value)
            workflow.require(events, "Failed-check repair requires repository history")
            reference = {"path": authorized["path"], "sha256": authorized["sha256"]}
            for _, path, event in events:
                prior = event.get("slice_failed_check_reservation")
                if isinstance(prior, dict) and prior.get("path") == reference["path"]:
                    workflow.require(prior == reference, "Failed-check reservation differs from its original")
                    workflow.validate_history(str(contract), repo)
                    return {"status": "reserved", "state_path": str(path), "reservation": reference}
            previous_path, previous = events[-1][1:]
            workflow.require(str(previous_path) == auth["previous_state_path"]
                             and workflow.guarded_sha(previous_path, value) == auth["previous_state_sha256"],
                             "Repository changed before failed-check reservation")
            scope = sorted(set(previous.get("scope", [])) | set(previous.get("source_scope", [])))
            workflow.fresh(value, repo, previous["source_manifest"], scope, previous.get("excludes", []))
            for identifier, original in auth["starting_slices"].items():
                rows = workflow.history(contract.parent / repo / "slices" / identifier, value)
                workflow.require(rows and str(rows[-1][1]) == original["state_path"]
                                 and workflow.guarded_sha(rows[-1][1], value) == original["state_sha256"],
                                 "Slice changed before failed-check reservation")
            workflow.check_related_budgets(value, repo, str(contract))
            audited = workflow.validate_history(str(contract), repo)
            settlement_hashes = {}
            settled = require_settled_writers(contract, value, repo, workflow=workflow, journal=journal,
                                              agent=attribution.phase.agent_operation, expected_hashes=settlement_hashes)
            budget = dict(audited["gate_fix_budget"])
            workflow.require(budget["remaining_attempts"] > 0, "Gate-fix budget exhausted")
            workflow.require(previous.get("gate_fix_count", 0) == budget["current_used_attempts"],
                             "Repository gate-fix counter differs from the audited budget")
            count = budget["current_used_attempts"] + 1
            budget["current_used_attempts"] = count
            budget["cumulative_used_attempts"] += 1
            budget["remaining_attempts"] = max(0, budget["limit"] - budget["cumulative_used_attempts"])
            proof = workflow.guarded_load(auth["attribution_path"], value)
            boundary, intent = load("slice_failed_check_authorization").publication_paths(
                contract.parent / "operations", Path(authorized["path"]))
            seals = workflow.extend_seals(value, previous, [str(previous_path), authorized["path"],
                                          str(boundary), str(intent), auth["attribution_path"],
                                          *proof["artifact_hashes"], *settled], None)
            prior_seals = previous.get("artifact_hashes", {})
            workflow.require(all(seals.get(path) == digest and prior_seals.get(path, digest) == digest
                                 for path, digest in settlement_hashes.items()),
                             "Settled check evidence changed before reservation publication")
            event = {**previous, "sequence": len(events) + 1, "at": datetime.now(timezone.utc).isoformat(),
                     "gate_fix_count": count, "gate_fix_budget": budget, "slice_failed_check_reservation": reference,
                     "slice_failed_check_settlement_paths": settled,
                     "artifact_hashes": seals}
            event.pop("slice_failed_check_recovery_path", None)
            output = contract.parent / repo / ("state-" + str(len(events) + 1) + ".json")
            workflow.guard_path(output, value)
            workflow.state.write_once(output, event, pinned=True)
            return {"status": "reserved", "state_path": str(output), "reservation": reference}
