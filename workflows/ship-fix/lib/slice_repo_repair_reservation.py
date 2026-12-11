"""Reserve one repo-review pass before any accepted slice is reopened."""

from contextlib import ExitStack
from datetime import datetime, timezone
import importlib.util
import os
from pathlib import Path


spec = importlib.util.spec_from_file_location("ship_slice_repo_reservation_authorization",
                                              Path(__file__).with_name("slice_repo_repair_authorization.py"))
authorization = importlib.util.module_from_spec(spec)
spec.loader.exec_module(authorization)


def pending(contract_path, repo, *, workflow):
    """Return the immutable reservation tied to the current review, if any."""
    contract = Path(contract_path)
    value = workflow.contract(str(contract))
    events = workflow.history(contract.parent / repo, value)
    if not events or events[-1][2].get("status") != "needs-fix":
        return None
    state_path, state = events[-1][1:]
    state_sha = workflow.guarded_sha(state_path, value)
    directory = workflow.guarded_resolve(contract.parent.absolute(), value) / repo / "review-reservations"
    path = directory / (state_sha + ".json")
    workflow.guard_path(path, value)
    if not workflow.guarded_exists(path, value):
        return None
    record = workflow.guarded_load(path, value)
    workflow.require(isinstance(record, dict) and set(record) == {"schema_version", "run_id", "repo", "state_path",
                     "state_sha256", "contract_sha256", "authorization_path", "authorization_sha256",
                     "review_fix_count", "remaining_before", "at"} and record.get("schema_version") == 1
                     and record.get("run_id") == value["run_id"] and record.get("repo") == repo
                     and isinstance(record.get("state_path"), str)
                     and workflow.guarded_resolve(record["state_path"], value) == workflow.guarded_resolve(state_path, value)
                     and record.get("state_sha256") == state_sha
                     and record.get("contract_sha256") == workflow.guarded_sha(contract, value)
                     and record.get("review_fix_count") == state.get("review_fix_count", 0)
                     and type(record.get("remaining_before")) is int and record["remaining_before"] > 0,
                     "Invalid slice repo review reservation")
    auth = authorization.verify_historical(contract, repo, record["authorization_path"], record["authorization_sha256"],
                                           workflow=workflow)
    route = workflow.guarded_load(auth["routing_path"], value)
    workflow.require(workflow.guarded_resolve(auth["previous_state_path"], value) == workflow.guarded_resolve(state_path, value)
                     and auth["previous_state_sha256"] == state_sha
                     and record["remaining_before"] == route["budget"]["remaining_passes"]
                     and workflow.timestamp(state["at"]) <= workflow.timestamp(auth["at"])
                     <= workflow.timestamp(record["at"]) <= datetime.now(timezone.utc),
                     "Slice repo reservation differs from its reviewed state")
    return {"path": str(path), "sha256": workflow.guarded_sha(path, value), "record": record, "authorization": auth}


def verify_historical(contract_path, repo, path, expected_sha, state_path, *, workflow, slice_cache=None):
    """Verify a consumed reservation against the exact earlier needs-fix state."""
    contract, path, state_path = Path(contract_path), Path(path), Path(state_path)
    value = workflow.contract(str(contract))
    workflow.require(path.is_absolute() and state_path.is_absolute() and workflow.guarded_sha(path, value) == expected_sha,
                     "Slice repo reservation changed")
    record = workflow.guarded_load(path, value)
    state = workflow.guarded_load(state_path, value)
    state_sha = workflow.guarded_sha(state_path, value)
    directory = workflow.guarded_resolve(contract.parent.absolute(), value) / repo / "review-reservations"
    workflow.require(workflow.guarded_resolve(path, value) == directory / (state_sha + ".json")
                     and isinstance(record, dict) and set(record) == {"schema_version", "run_id", "repo", "state_path",
                     "state_sha256", "contract_sha256", "authorization_path", "authorization_sha256",
                     "review_fix_count", "remaining_before", "at"}
                     and record.get("schema_version") == 1 and record.get("run_id") == value["run_id"]
                     and record.get("repo") == repo and isinstance(record.get("state_path"), str)
                     and workflow.guarded_resolve(record["state_path"], value) == workflow.guarded_resolve(state_path, value)
                     and record.get("state_sha256") == state_sha and state.get("status") == "needs-fix"
                     and record.get("contract_sha256") == workflow.guarded_sha(contract, value)
                     and record.get("review_fix_count") == state.get("review_fix_count", 0),
                     "Invalid historical slice repo reservation")
    auth = authorization.verify_historical(contract, repo, record["authorization_path"], record["authorization_sha256"],
                                           workflow=workflow, slice_cache=slice_cache)
    route = workflow.guarded_load(auth["routing_path"], value)
    workflow.require(workflow.guarded_resolve(auth["previous_state_path"], value) == workflow.guarded_resolve(state_path, value)
                     and auth["previous_state_sha256"] == state_sha
                     and type(record.get("remaining_before")) is int and record["remaining_before"] > 0
                     and record["remaining_before"] == route["budget"]["remaining_passes"]
                     and workflow.timestamp(state["at"]) <= workflow.timestamp(auth["at"])
                     <= workflow.timestamp(record["at"]) <= datetime.now(timezone.utc),
                     "Historical slice repo reservation differs from its reviewed state")
    return {"path": str(path), "sha256": expected_sha, "record": record, "authorization": auth}


def reserve(contract_path, repo, *, workflow, journal):
    """Publish the reservation under repository and run locks before dispatch."""
    contract = Path(contract_path)
    existing = pending(contract, repo, workflow=workflow)
    if existing:
        return {"status": "reserved", **existing}
    try:
        published = authorization.publish(contract, repo, workflow=workflow, journal=journal)
    except ValueError as error:
        if str(error) != "Repo review changed before autonomous authorization":
            raise
        existing = pending(contract, repo, workflow=workflow)
        if existing:
            return {"status": "reserved", **existing}
        raise
    if published["status"] != "ready":
        if published.get("reason") == "Existing repository repair reservation needs recovery":
            existing = pending(contract, repo, workflow=workflow)
            if existing:
                return {"status": "reserved", **existing}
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
                                 "Another slice repo recovery is reserved")
                return {"status": "reserved", **existing}
            value = workflow.contract(str(contract))
            route = authorization.routing.verify_historical(contract, repo, published["record"]["routing_path"],
                                                               published["record"]["routing_sha256"], workflow=workflow)
            workflow.require(authorization.routing.inspect(contract, repo, workflow=workflow) == route,
                             "Repo review changed before reservation")
            budget = workflow.review_budget_status(str(contract), repo)
            workflow.require(budget.get("status") == "valid" and budget.get("source_matches_state") is True
                             and budget.get("remaining_passes", 0) > 0 and not budget.get("reserved_passes", 0),
                             "Repo review-fix budget is unavailable")
            events = workflow.history(contract.parent / repo, value)
            previous_path, previous = events[-1][1:]
            record = {"schema_version": 1, "run_id": value["run_id"], "repo": repo, "state_path": str(previous_path),
                      "state_sha256": workflow.guarded_sha(previous_path, value), "contract_sha256": workflow.guarded_sha(contract, value),
                      "authorization_path": published["path"], "authorization_sha256": published["sha256"],
                      "review_fix_count": previous.get("review_fix_count", 0), "remaining_before": budget["remaining_passes"],
                      "at": datetime.now(timezone.utc).isoformat()}
            path = workflow.guarded_resolve(contract.parent.absolute(), value) / repo / "review-reservations" / (record["state_sha256"] + ".json")
            workflow.guard_path(path, value)
            with workflow.state.open_directory(path.parent, create=True):
                pass
            try:
                journal.publish(path, record, policy_contract=str(contract))
            except FileExistsError:
                workflow.require(workflow.guarded_load(path, value) == record, "Slice repo reservation changed")
            observed = pending(contract, repo, workflow=workflow)
            workflow.require(observed is not None and observed["record"] == record, "Slice repo reservation was not published")
            return {"status": "reserved", **observed}
