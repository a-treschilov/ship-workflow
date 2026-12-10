"""Derive slice plan-gap authority solely from an existing autonomous run."""

from contextlib import ExitStack
from datetime import datetime, timezone
import importlib.util
import os
from pathlib import Path


def load_routing():
    spec = importlib.util.spec_from_file_location("ship_slice_plan_gap_authorization_routing",
                                                  Path(__file__).with_name("slice_plan_gap_routing.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def derive(contract, value, repo, routing_path, routing_sha, route, *, workflow):
    """Bind the checker, exact contributors, their authors and approved write scopes."""
    policy = value.get("autonomy")
    workflow.require(isinstance(policy, dict) and policy.get("approved_by") == "user"
                     and isinstance(policy.get("user_authorization"), str) and policy["user_authorization"].strip(),
                     "Slice plan-gap requires the original autonomous authorization")
    workflow.require(route.get("status") == "ready", "Slice plan-gap routing is not ready")
    previous = workflow.guarded_load(route["state_path"], value)
    workflow.require(workflow.timestamp(policy["approved_at"]) <= workflow.timestamp(previous["at"]),
                     "Autonomous authorization postdates the plan-gap state")
    source_path = previous["source_manifest"]
    source_sha = workflow.guarded_sha(source_path, value)
    workflow.require(previous.get("artifact_hashes", {}).get(source_path) == source_sha,
                     "Plan-gap state does not seal its source")
    schedule, plan = workflow.checked_slice_schedule(value, repo, route["schedule_path"])
    workflow.require(plan["schedule_sha256"] == route["schedule_sha256"], "Plan-gap schedule changed")
    slices = {item["id"]: item for item in schedule["slices"]}
    workflow.require(set(slices) == set(route["accepted_slices"]), "Plan-gap slice references differ")
    starting, write_scopes = {}, {}
    for identifier, ref in route["accepted_slices"].items():
        starting[identifier] = {"state_path": ref["path"], "state_sha256": ref["sha256"],
                                "author_agent_id": ref["author_agent_id"]}
        if identifier in route["edited_slices"]:
            scope = slices[identifier].get("write_scope")
            workflow.require(isinstance(scope, list) and scope and all(isinstance(item, str) and item for item in scope),
                             "Plan-gap contributor has no approved write scope")
            write_scopes[identifier] = list(scope)
    return {"schema_version": workflow.VERSION, "kind": "autonomous-slice-plan-gap-v1", "run_id": value["run_id"],
            "repo": repo, "contract_path": str(contract), "contract_sha256": route["contract_sha256"],
            "schedule_path": route["schedule_path"], "schedule_sha256": route["schedule_sha256"],
            "previous_state_path": route["state_path"], "previous_state_sha256": route["state_sha256"],
            "assessment_path": route["assessment_path"], "assessment_sha256": route["assessment_sha256"],
            "routing_path": str(routing_path), "routing_sha256": routing_sha,
            "user_authorization": policy["user_authorization"], "approved_at": policy["approved_at"],
            "autonomy_sha256": workflow.state.digest(policy), "start_manifest_path": source_path,
            "start_manifest_sha256": source_sha, "starting_slices": starting, "write_scopes": write_scopes,
            "criterion_slices": route["criterion_slices"], "recertify_slices": route["dependent_slices"],
            "execution_order": route["execution_order"]}


def publish(contract_path, repo, assessment_path, *, workflow, journal):
    """Seal run-authorized scope after rechecking the checker result under locks."""
    contract = Path(contract_path)
    workflow.require(contract.is_absolute() and contract.name == "contract.json", "Invalid slice plan-gap contract")
    routing = load_routing()
    published = routing.publish(contract, repo, assessment_path, workflow=workflow, journal=journal)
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
            value = workflow.contract(str(contract))
            route = routing.verify_historical(contract, repo, published["path"], published["sha256"], workflow=workflow)
            workflow.require(routing.inspect(contract, repo, assessment_path, workflow=workflow) == route,
                             "Slice plan-gap changed before authorization")
            record = derive(contract, value, repo, published["path"], published["sha256"], route, workflow=workflow)
            directory = workflow.guarded_resolve(contract.parent.absolute(), value) / repo / "plan-gap-authorizations"
            path = directory / (route["state_sha256"] + "-" + route["assessment_sha256"] + ".json")
            workflow.guard_path(path, value)
            with workflow.state.open_directory(directory, create=True):
                pass
            if workflow.guarded_exists(path, value):
                saved = workflow.guarded_load(path, value)
                record["at"] = saved.get("at") if isinstance(saved, dict) else None
            else:
                record["at"] = datetime.now(timezone.utc).isoformat()
            previous = workflow.guarded_load(route["state_path"], value)
            workflow.require(workflow.timestamp(previous["at"]) <= workflow.timestamp(record["at"]) <= datetime.now(timezone.utc),
                             "Slice plan-gap authorization has an invalid observation time")
            try:
                journal.publish(path, record, policy_contract=str(contract))
            except FileExistsError:
                workflow.require(workflow.guarded_load(path, value) == record, "Slice plan-gap authorization changed")
            workflow.require(routing.inspect(contract, repo, assessment_path, workflow=workflow) == route,
                             "Slice plan-gap changed during authorization")
            return {"status": "ready", "path": str(path), "sha256": workflow.guarded_sha(path, value), "record": record}


def verify_historical(contract_path, repo, path, expected_sha, *, workflow, slice_cache=None):
    """Verify the authority and its prior routing after a slice has changed."""
    contract, path = Path(contract_path), Path(path)
    value = workflow.contract(str(contract))
    workflow.require(contract.is_absolute() and path.is_absolute() and workflow.guarded_sha(path, value) == expected_sha,
                     "Slice plan-gap authorization changed")
    record = workflow.guarded_load(path, value)
    workflow.require(isinstance(record, dict) and isinstance(record.get("routing_path"), str)
                     and isinstance(record.get("routing_sha256"), str), "Invalid slice plan-gap authorization")
    route = load_routing().verify_historical(contract, repo, record["routing_path"], record["routing_sha256"],
                                              workflow=workflow, slice_cache=slice_cache)
    directory = workflow.guarded_resolve(contract.parent.absolute(), value) / repo / "plan-gap-authorizations"
    workflow.require(path == directory / (route["state_sha256"] + "-" + route["assessment_sha256"] + ".json"),
                     "Invalid slice plan-gap authorization location")
    expected = derive(contract, value, repo, record["routing_path"], record["routing_sha256"], route, workflow=workflow)
    expected["at"] = record.get("at")
    previous = workflow.guarded_load(route["state_path"], value)
    workflow.require(record == expected and workflow.timestamp(previous["at"]) <= workflow.timestamp(record["at"])
                     <= datetime.now(timezone.utc), "Slice plan-gap authorization differs")
    return record
