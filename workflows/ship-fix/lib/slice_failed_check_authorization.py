"""Bind independently attributed check failures to original scoped authors.

Publishing this evidence does not itself reserve budget or dispatch a writer.
"""

from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import hashlib
import importlib.util
import os
from pathlib import Path
import time


class PublicationUncertain(RuntimeError):
    def __init__(self, path, reason):
        super().__init__(reason)
        self.path = str(path)


class PublicationDeadlineExpired(TimeoutError):
    pass


def load(name):
    spec = importlib.util.spec_from_file_location("ship_failed_check_authorization_" + name,
                                                  Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@contextmanager
def run_lock(contract, repo, deadline, *, workflow):
    with ExitStack() as stack:
        while True:
            if deadline is not None and datetime.now(timezone.utc) >= deadline:
                raise TimeoutError("Autonomous deadline expired while waiting for authorization run lock")
            try:
                stack.enter_context(workflow.prepare_run_artifact(str(contract), repo, nonblocking=deadline is not None))
                break
            except BlockingIOError:
                if deadline is None:
                    raise
                time.sleep(min(0.05, max(0, (deadline - datetime.now(timezone.utc)).total_seconds())))
        yield


def derive(contract, value, repo, path, digest, record, *, workflow):
    policy = value.get("autonomy")
    workflow.require(isinstance(policy, dict) and policy.get("approved_by") == "user"
                     and isinstance(policy.get("user_authorization"), str) and policy["user_authorization"].strip(),
                     "Failed-check repair requires the original autonomous authorization")
    route = record["routing"]
    workflow.require(route.get("status") == "ready" and route.get("edited_slices")
                     and route.get("execution_order"), "Failed-check attribution is not actionable")
    previous = workflow.guarded_load(record["state_path"], value)
    workflow.require(workflow.timestamp(policy["approved_at"]) <= workflow.timestamp(previous["at"]),
                     "Autonomous authorization postdates the failed check")
    schedule_path = value["slice_schedules"][repo]["path"]
    schedule, plan = workflow.checked_slice_schedule(value, repo, schedule_path)
    items = {item["id"]: item for item in schedule["slices"]}
    workflow.require(set(items) == set(record["slice_states"]), "Failed-check slice history differs from schedule")
    names = workflow.source_names(value, repo)
    write_scopes = {}
    for identifier in route["edited_slices"]:
        paths = route["edit_paths"].get(identifier)
        workflow.require(identifier in items and isinstance(paths, list) and paths
                         and all(workflow.in_scope(item, items[identifier]["write_scope"], names) for item in paths),
                         "Failed-check repair scope differs from the original slice")
        write_scopes[identifier] = list(paths)
    source_path = previous["source_manifest"]
    source_sha = workflow.guarded_sha(source_path, value)
    workflow.require(previous.get("artifact_hashes", {}).get(source_path) == source_sha,
                     "Failed-check predecessor does not seal its source")
    starting = {identifier: {"state_path": ref["path"], "state_sha256": ref["sha256"],
                              "author_agent_id": ref["author_agent_id"]}
                for identifier, ref in record["slice_states"].items()}
    return {"schema_version": workflow.VERSION, "kind": "autonomous-slice-failed-check-v1",
            "run_id": value["run_id"], "repo": repo, "contract_path": str(contract),
            "contract_sha256": workflow.guarded_sha(contract, value), "stage": record["stage"],
            "failed_phase": record["failed_phase"], "attribution_path": str(path), "attribution_sha256": digest,
            "previous_state_path": record["state_path"], "previous_state_sha256": record["state_sha256"],
            "schedule_path": schedule_path, "schedule_sha256": plan["schedule_sha256"],
            "user_authorization": policy["user_authorization"], "approved_at": policy["approved_at"],
            "autonomy_sha256": workflow.state.digest(policy), "start_manifest_path": source_path,
            "start_manifest_sha256": source_sha, "starting_slices": starting, "write_scopes": write_scopes,
            "recertify_slices": route["dependent_slices"], "execution_order": route["execution_order"]}


def verify_historical(contract_path, repo, path, expected_sha, *, attribution=None, inherited_policy=()):
    # This audit loads transitive helpers whose reads do not yet all accept an
    # inherited policy. Refuse before loading them rather than drop exclusions.
    if inherited_policy:
        raise ValueError("Failed-check authorization cannot yet audit inherited read exclusions")
    attribution = attribution or load("slice_failed_check_attribution")
    workflow = attribution.workflow
    contract, path = Path(contract_path), Path(path)
    value = workflow.contract(str(contract))
    workflow.require(contract.is_absolute() and path.is_absolute() and workflow.guarded_sha(path, value) == expected_sha,
                     "Failed-check authorization changed")
    saved = workflow.guarded_load(path, value)
    workflow.require(isinstance(saved, dict) and isinstance(saved.get("attribution_path"), str)
                     and isinstance(saved.get("attribution_sha256"), str), "Invalid failed-check authorization")
    record = load("slice_failed_check_proof").verify(contract, repo, saved["attribution_path"],
                                                       saved["attribution_sha256"], attribution=attribution)
    directory = workflow.guarded_resolve(contract.parent.absolute(), value) / repo / "failed-check-authorizations"
    workflow.require(path == directory / (record["state_sha256"] + "-" + saved["attribution_sha256"] + ".json"),
                     "Invalid failed-check authorization location")
    expected = derive(contract, value, repo, saved["attribution_path"], saved["attribution_sha256"], record, workflow=workflow)
    expected["at"] = saved.get("at")
    previous = workflow.guarded_load(record["state_path"], value)
    workflow.require(saved == expected and workflow.timestamp(previous["at"]) <= workflow.timestamp(saved["at"])
                     <= datetime.now(timezone.utc), "Failed-check authorization differs")
    return saved


def publish(project, contract_path, repo, attribution_path, attribution_sha, *, attribution=None):
    attribution = attribution or load("slice_failed_check_attribution")
    workflow, journal = attribution.workflow, attribution.journal
    project, contract = Path(project), Path(contract_path)
    binding = workflow.state.controller_binding.current()
    if binding is not None and binding.get("inherited_policy"):
        raise ValueError("Failed-check authorization cannot yet audit inherited read exclusions")
    workflow.require(project.is_absolute() and contract.is_absolute() and contract.name == "contract.json",
                     "Invalid failed-check authorization contract")
    value = workflow.contract(str(contract))
    locks = workflow.repo_handoffs.consumer_locks(value, repo, workflow=workflow, journal=journal)
    operations = workflow.guarded_resolve(contract.parent.absolute(), value) / "operations"
    deadline = journal.autonomous_deadline(str(contract)) if workflow.guarded_exists(operations / "scheduler-start.json", value) else None
    workflow.require(deadline is not None or not any(workflow.guarded_exists(operations / name, value)
                     for name in ("scheduler.lock", "supervisor-config.json")), "Autonomous deadline binding is missing")
    with ExitStack() as stack:
        for descriptor in journal.acquire_repository_locks(locks, deadline=deadline.isoformat() if deadline else None):
            stack.callback(os.close, descriptor)
        with run_lock(contract, repo, deadline, workflow=workflow):
            value = workflow.contract(str(contract))
            record = load("slice_failed_check_proof").verify(contract, repo, attribution_path, attribution_sha,
                                                               attribution=attribution)
            events = workflow.history(contract.parent / repo, value)
            workflow.require(events and str(events[-1][1]) == record["state_path"]
                             and workflow.guarded_sha(events[-1][1], value) == record["state_sha256"],
                             "Repository changed before failed-check authorization")
            previous = events[-1][2]
            scope = sorted(set(previous.get("scope", [])) | set(previous.get("source_scope", [])))
            workflow.fresh(value, repo, previous["source_manifest"], scope, previous.get("excludes", []))
            for identifier, reference in record["slice_states"].items():
                rows = workflow.history(contract.parent / repo / "slices" / identifier, value)
                workflow.require(rows and str(rows[-1][1]) == reference["path"]
                                 and workflow.guarded_sha(rows[-1][1], value) == reference["sha256"],
                                 "Slice changed before failed-check authorization")
            result = derive(contract, value, repo, attribution_path, attribution_sha, record, workflow=workflow)
            directory = workflow.guarded_resolve(contract.parent.absolute(), value) / repo / "failed-check-authorizations"
            path = directory / (record["state_sha256"] + "-" + attribution_sha + ".json")
            workflow.guard_path(path, value)
            try:
                workflow.guard_path(directory.parent, value)
                with workflow.state.open_directory(directory, create=True):
                    pass
                # The containing directory entry also has to survive a crash.
                with journal.open_directory(directory.parent) as parent:
                    os.fsync(parent)
                existing = workflow.guarded_exists(path, value)
            except (ValueError, OSError, TypeError, KeyError) as error:
                raise PublicationUncertain(path, "Authorization location could not be reconciled: " + str(error)) from error
            if existing:
                try:
                    saved = workflow.guarded_load(path, value)
                    workflow.require(isinstance(saved, dict) and isinstance(saved.get("at"), str),
                                     "Invalid existing failed-check authorization")
                    result["at"] = saved["at"]
                except (ValueError, OSError, TypeError, KeyError) as error:
                    raise PublicationUncertain(path, "Existing authorization could not be read: " + str(error)) from error
            else:
                result["at"] = datetime.now(timezone.utc).isoformat()
            def check_deadline():
                if deadline is not None and datetime.now(timezone.utc) >= deadline:
                    raise PublicationDeadlineExpired("Autonomous deadline expired before failed-check authorization publication")
            intent_path = operations / ("failed-check-authorization-" + hashlib.sha256(str(path).encode()).hexdigest() + "-intent.json")
            workflow.guard_path(intent_path, value)
            intended = {"schema_version": 1, "contract_sha256": workflow.guarded_sha(contract, value),
                        "authorization_path": str(path), "attribution_sha256": attribution_sha}
            try:
                if workflow.guarded_exists(intent_path, value):
                    workflow.require(workflow.guarded_load(intent_path, value) == intended,
                                     "Failed-check authorization intent changed")
                    # The link may be visible even when the previous directory
                    # sync failed. Confirm the intent before accepting the result.
                    with journal.open_directory(intent_path.parent) as parent:
                        os.fsync(parent)
                    if not existing:
                        raise PublicationUncertain(path, "Authorization intent exists but its publication is not confirmed")
                elif not existing:
                    journal.publish(intent_path, intended, policy_contract=str(contract), before_link=check_deadline)
            except PublicationUncertain:
                raise
            except (ValueError, OSError, TypeError, KeyError) as error:
                raise PublicationUncertain(path, "Authorization intent requires reconciliation: " + str(error)) from error
            if deadline is not None and datetime.now(timezone.utc) >= deadline:
                if existing:
                    raise PublicationUncertain(path, "Existing authorization durability requires reconciliation after the deadline")
                raise PublicationUncertain(path, "Authorization intent was recorded but the deadline expired before publication")
            if existing:
                try:
                    workflow.require(workflow.guarded_load(path, value) == result, "Failed-check authorization changed")
                    # A prior link may be visible even when its directory fsync
                    # failed. Confirm durability before accepting the duplicate.
                    with journal.open_directory(path.parent) as parent:
                        os.fsync(parent)
                except (ValueError, OSError, TypeError, KeyError) as error:
                    raise PublicationUncertain(path, "Existing authorization could not be reconciled: " + str(error)) from error
            else:
                try:
                    journal.publish(path, result, policy_contract=str(contract), before_link=check_deadline)
                except PublicationDeadlineExpired as error:
                    raise PublicationUncertain(path, "Authorization intent was recorded but publication missed the deadline") from error
                except (OSError, ValueError, TypeError, KeyError) as error:
                    raise PublicationUncertain(path, "Authorization publication outcome is uncertain: " + str(error)) from error
            try:
                digest = workflow.guarded_sha(path, value)
                verify_historical(contract, repo, path, digest, attribution=attribution)
            except (ValueError, OSError, TypeError, KeyError) as error:
                raise PublicationUncertain(path, "Published authorization could not be verified: " + str(error)) from error
            return {"status": "authorized", "path": str(path), "sha256": digest, "record": result}
