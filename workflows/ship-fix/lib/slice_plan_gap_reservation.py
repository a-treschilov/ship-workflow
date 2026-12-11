"""Reserve one repository pass before dispatching any sliced plan-gap author."""

from contextlib import ExitStack
from datetime import datetime, timezone
import importlib.util
import os
from pathlib import Path


def load(name):
    spec = importlib.util.spec_from_file_location("ship_slice_plan_gap_reservation_" + name,
                                                  Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def gate_reservation_successor(previous_path, previous, current, *, value, workflow):
    """Recognize only a sealed, budgeted gate reservation after the gap anchor.

    Full history validation separately checks the failure evidence and budget lineage.
    This narrow check must never treat an arbitrary same-status event as the anchor's
    descendant, because that would silently transfer the plan-gap authorization.
    """
    allowed = {"sequence", "at", "gate_fix_count", "gate_fix_budget", "slice_gate_reservation", "artifact_hashes"}
    reference = current.get("slice_gate_reservation")
    if not (previous.get("status") == current.get("status") == "gates-passed"
            and isinstance(reference, dict)
            and set(reference) == {"path", "sha256", "slice_id", "slice_state_path", "slice_state_sha256"}
            and reference != previous.get("slice_gate_reservation")
            and {key: item for key, item in current.items() if key not in allowed}
                == {key: item for key, item in previous.items() if key not in allowed}
            and current.get("sequence") == previous.get("sequence", 0) + 1
            and type(previous.get("gate_fix_count", 0)) is int
            and current.get("gate_fix_count") == previous.get("gate_fix_count", 0) + 1):
        return False
    seals = current.get("artifact_hashes")
    return (isinstance(seals, dict)
            and seals.get(str(previous_path)) == workflow.guarded_sha(previous_path, value)
            and seals.get(reference["path"]) == reference["sha256"]
            and all(seals.get(path) == digest for path, digest in previous.get("artifact_hashes", {}).items()))


def verify_historical(contract_path, repo, path, expected_sha, state_path, *, workflow, slice_cache=None):
    """Check a reserved pass against its immutable earlier state and authority."""
    contract, path, state_path = Path(contract_path), Path(path), Path(state_path)
    value = workflow.contract(str(contract))
    workflow.require(contract.is_absolute() and path.is_absolute() and state_path.is_absolute()
                     and workflow.guarded_sha(path, value) == expected_sha, "Slice plan-gap reservation changed")
    record = workflow.guarded_load(path, value)
    state = workflow.guarded_load(state_path, value)
    state_sha = workflow.guarded_sha(state_path, value)
    directory = workflow.guarded_resolve(contract.parent.absolute(), value) / repo / "plan-gap-reservations"
    fields = {"schema_version", "run_id", "repo", "state_path", "state_sha256", "contract_sha256",
              "authorization_path", "authorization_sha256", "review_fix_count", "remaining_before", "at"}
    workflow.require(isinstance(record, dict) and set(record) == fields and record.get("schema_version") == 1
                     and record.get("run_id") == value["run_id"] and record.get("repo") == repo
                     and record.get("state_path") == str(state_path) and record.get("state_sha256") == state_sha
                     and state.get("status") == "gates-passed" and record.get("contract_sha256") == workflow.guarded_sha(contract, value)
                     and record.get("review_fix_count") == state.get("review_fix_count", 0),
                     "Invalid slice plan-gap reservation")
    auth = load("slice_plan_gap_authorization").verify_historical(contract, repo, record["authorization_path"],
        record["authorization_sha256"], workflow=workflow, slice_cache=slice_cache)
    workflow.require(path == directory / (state_sha + "-" + auth["assessment_sha256"] + ".json")
                     and auth["previous_state_path"] == str(state_path) and auth["previous_state_sha256"] == state_sha,
                     "Slice plan-gap reservation differs from its authority")
    route = workflow.guarded_load(auth["routing_path"], value)
    workflow.require(type(record.get("remaining_before")) is int and record["remaining_before"] > 0
                     and record["remaining_before"] == route["budget"]["remaining_passes"]
                     and workflow.timestamp(state["at"]) <= workflow.timestamp(auth["at"])
                     <= workflow.timestamp(record["at"]) <= datetime.now(timezone.utc),
                     "Slice plan-gap reservation has an invalid budget or time")
    return {"path": str(path), "sha256": expected_sha, "record": record, "authorization": auth}


def pending(contract_path, repo, *, workflow, events=None):
    """Return the active reservation, if the current repository state has one."""
    contract = Path(contract_path)
    value = workflow.contract(str(contract))
    if events is None:
        events = workflow.history(contract.parent / repo, value)
    if not events or events[-1][2].get("status") != "gates-passed":
        return None
    anchor = len(events) - 1
    while anchor and gate_reservation_successor(events[anchor - 1][1], events[anchor - 1][2], events[anchor][2],
                                                 value=value, workflow=workflow):
        anchor -= 1
    state_path = events[anchor][1]
    state_sha = workflow.guarded_sha(state_path, value)
    directory = workflow.guarded_resolve(contract.parent.absolute(), value) / repo / "plan-gap-reservations"
    workflow.guard_path(directory, value)
    if not workflow.guarded_exists(directory, value):
        return None
    candidates = [name for name in workflow.guarded_names(directory, value)
                  if name.startswith(state_sha + "-") and name.endswith(".json")]
    workflow.require(len(candidates) <= 1, "Competing slice plan-gap reservations")
    if not candidates:
        return None
    path = directory / candidates[0]
    return verify_historical(contract, repo, path, workflow.guarded_sha(path, value), state_path, workflow=workflow)


def reserve(contract_path, repo, assessment_path, *, workflow, journal):
    """Atomically reserve the original user-authorized review pass."""
    contract = Path(contract_path)
    existing = pending(contract, repo, workflow=workflow)
    if existing:
        workflow.require(existing["authorization"]["assessment_path"] == str(assessment_path),
                         "Another assessment already reserved this pass")
        return {"status": "reserved", **existing}
    authorization = load("slice_plan_gap_authorization")
    published = authorization.publish(contract, repo, assessment_path, workflow=workflow, journal=journal)
    if published["status"] != "ready":
        return published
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
            existing = pending(contract, repo, workflow=workflow)
            if existing:
                workflow.require(existing["record"]["authorization_path"] == published["path"]
                                 and existing["record"]["authorization_sha256"] == published["sha256"],
                                 "Another slice plan-gap is reserved")
                return {"status": "reserved", **existing}
            value = workflow.contract(str(contract))
            auth = authorization.verify_historical(contract, repo, published["path"], published["sha256"], workflow=workflow)
            route = workflow.guarded_load(auth["routing_path"], value)
            workflow.require(load("slice_plan_gap_routing").inspect(contract, repo, assessment_path, workflow=workflow) == route,
                             "Slice plan-gap changed before reservation")
            budget = workflow.review_budget_status(str(contract), repo)
            workflow.require(budget.get("status") == "valid" and budget.get("source_matches_state") is True
                             and budget.get("remaining_passes", 0) > 0 and not budget.get("reserved_passes", 0),
                             "Slice plan-gap budget is unavailable")
            events = workflow.history(contract.parent / repo, value)
            state_path, state = events[-1][1:]
            record = {"schema_version": 1, "run_id": value["run_id"], "repo": repo, "state_path": str(state_path),
                      "state_sha256": workflow.guarded_sha(state_path, value), "contract_sha256": workflow.guarded_sha(contract, value),
                      "authorization_path": published["path"], "authorization_sha256": published["sha256"],
                      "review_fix_count": state.get("review_fix_count", 0), "remaining_before": budget["remaining_passes"],
                      "at": datetime.now(timezone.utc).isoformat()}
            path = workflow.guarded_resolve(contract.parent.absolute(), value) / repo / "plan-gap-reservations" / (
                record["state_sha256"] + "-" + auth["assessment_sha256"] + ".json")
            workflow.guard_path(path, value)
            with workflow.state.open_directory(path.parent, create=True):
                pass
            try:
                journal.publish(path, record, policy_contract=str(contract))
            except FileExistsError:
                workflow.require(workflow.guarded_load(path, value) == record, "Slice plan-gap reservation changed")
            observed = pending(contract, repo, workflow=workflow)
            workflow.require(observed is not None and observed["record"] == record, "Slice plan-gap reservation was not published")
            return {"status": "reserved", **observed}
