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
    workflow.validate_history(str(contract), repo, _snapshot=snapshot)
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
        with workflow.prepare_run_artifact(str(contract), repo):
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
            budget = dict(audited["gate_fix_budget"])
            workflow.require(budget["remaining_attempts"] > 0, "Gate-fix budget exhausted")
            workflow.require(previous.get("gate_fix_count", 0) == budget["current_used_attempts"],
                             "Repository gate-fix counter differs from the audited budget")
            count = budget["current_used_attempts"] + 1
            budget["current_used_attempts"] = count
            budget["cumulative_used_attempts"] += 1
            budget["remaining_attempts"] = max(0, budget["limit"] - budget["cumulative_used_attempts"])
            proof = workflow.guarded_load(auth["attribution_path"], value)
            seals = workflow.extend_seals(value, previous, [str(previous_path), authorized["path"],
                                          auth["attribution_path"], *proof["artifact_hashes"]], None)
            event = {**previous, "sequence": len(events) + 1, "at": datetime.now(timezone.utc).isoformat(),
                     "gate_fix_count": count, "gate_fix_budget": budget, "slice_failed_check_reservation": reference,
                     "artifact_hashes": seals}
            output = contract.parent / repo / ("state-" + str(len(events) + 1) + ".json")
            workflow.guard_path(output, value)
            workflow.state.write_once(output, event, pinned=True)
            return {"status": "reserved", "state_path": str(output), "reservation": reference}
