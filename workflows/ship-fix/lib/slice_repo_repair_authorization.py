"""Bind autonomous repository-review slice work to the user's existing authorization."""

from contextlib import ExitStack
from datetime import datetime, timezone
import os
from pathlib import Path
import importlib.util


spec = importlib.util.spec_from_file_location("ship_slice_repo_repair_routing", Path(__file__).with_name("slice_repo_repair_plan.py"))
routing = importlib.util.module_from_spec(spec)
spec.loader.exec_module(routing)


def derive(contract, value, repo, route_path, route_sha, route, *, workflow):
    """Derive permitted existing paths from the immutable routing, without inventing user approval."""
    policy = value.get("autonomy")
    workflow.require(isinstance(policy, dict) and policy.get("approved_by") == "user"
                     and isinstance(policy.get("user_authorization"), str) and policy["user_authorization"].strip(),
                     "Slice repo repair requires the original autonomous authorization")
    workflow.require(route["status"] == "ready", "Slice repo review still has findings without a known owner")
    previous = workflow.guarded_load(route["state_path"], value)
    workflow.require(workflow.timestamp(policy["approved_at"]) <= workflow.timestamp(previous["at"]),
                     "Autonomous authorization postdates repo review")
    source_path = previous["source_manifest"]
    source_sha = workflow.guarded_sha(source_path, value)
    workflow.require(previous.get("artifact_hashes", {}).get(source_path) == source_sha,
                     "Repo review does not seal its source")
    starting, edit_paths = {}, {}
    for identifier, ref in route["accepted_slices"].items():
        event = workflow.guarded_load(ref["path"], value)
        starting[identifier] = {"state_path": ref["path"], "state_sha256": ref["sha256"],
                                "author_agent_id": ref["author_agent_id"]}
        if identifier in route["edited_slices"]:
            workflow.require(isinstance(event.get("touched"), list) and event["touched"], "Slice has no authorized existing paths")
            edit_paths[identifier] = sorted(set(event["touched"]))
    return {"schema_version": workflow.VERSION, "kind": "autonomous-slice-repo-review-v1", "run_id": value["run_id"], "repo": repo,
            "contract_path": str(contract), "contract_sha256": route["contract_sha256"],
            "schedule_sha256": route["schedule_sha256"], "previous_state_path": route["state_path"],
            "previous_state_sha256": route["state_sha256"], "review_path": route["review_path"],
            "review_sha256": route["review_sha256"], "routing_path": str(route_path), "routing_sha256": route_sha,
            "user_authorization": policy["user_authorization"], "approved_at": policy["approved_at"],
            "autonomy_sha256": workflow.state.digest(policy), "start_manifest_path": source_path,
            "start_manifest_sha256": source_sha, "starting_slices": starting, "edit_paths": edit_paths,
            "recertify_slices": route["dependent_slices"], "execution_order": route["execution_order"],
            "finding_slices": {item["id"]: item["owner_slices"] for item in route["findings"] if item["action"] == "repair"}}


def publish(contract_path, repo, *, workflow, journal):
    contract = Path(contract_path)
    value = workflow.contract(str(contract))
    policy = value.get("autonomy")
    workflow.require(isinstance(policy, dict) and policy.get("approved_by") == "user"
                     and isinstance(policy.get("user_authorization"), str) and policy["user_authorization"].strip(),
                     "Slice repo repair requires the original autonomous authorization")
    published = routing.publish(contract, repo, workflow=workflow, journal=journal)
    if published["status"] != "ready":
        return {**published, "reason": published.get("reason", "Repo review has findings without a known slice owner")}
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
            workflow.require(routing.inspect(contract, repo, workflow=workflow) == route,
                             "Repo review changed before autonomous authorization")
            record = derive(contract, value, repo, published["path"], published["sha256"], route, workflow=workflow)
            directory = workflow.guarded_resolve(contract.parent.absolute(), value) / repo / "review-authorizations"
            path = directory / (route["state_sha256"] + ".json")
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
                             "Autonomous slice repo authorization has an invalid observation time")
            try:
                journal.publish(path, record, policy_contract=str(contract))
            except FileExistsError:
                workflow.require(workflow.guarded_load(path, value) == record, "Autonomous slice repo authorization changed")
            workflow.require(routing.inspect(contract, repo, workflow=workflow) == route,
                             "Repo review changed during autonomous authorization")
            return {"status": "ready", "path": str(path), "sha256": workflow.guarded_sha(path, value), "record": record}


def verify_historical(contract_path, repo, path, expected_sha, *, workflow, slice_cache=None):
    contract, path = Path(contract_path), Path(path)
    value = workflow.contract(str(contract))
    workflow.require(workflow.guarded_sha(path, value) == expected_sha, "Autonomous slice repo authorization changed")
    record = workflow.guarded_load(path, value)
    workflow.require(isinstance(record, dict) and isinstance(record.get("routing_path"), str)
                     and isinstance(record.get("routing_sha256"), str), "Invalid autonomous slice repo authorization")
    route = routing.verify_historical(contract, repo, record["routing_path"], record["routing_sha256"], workflow=workflow,
                                      slice_cache=slice_cache)
    directory = workflow.guarded_resolve(contract.parent.absolute(), value) / repo / "review-authorizations"
    workflow.require(path == directory / (route["state_sha256"] + ".json"), "Invalid autonomous slice repo authorization path")
    expected = derive(contract, value, repo, record["routing_path"], record["routing_sha256"], route, workflow=workflow)
    expected["at"] = record.get("at")
    previous = workflow.guarded_load(route["state_path"], value)
    workflow.require(record == expected and workflow.timestamp(previous["at"]) <= workflow.timestamp(record["at"])
                     <= datetime.now(timezone.utc), "Autonomous slice repo authorization differs")
    return record
