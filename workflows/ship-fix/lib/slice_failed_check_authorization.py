"""Bind independently attributed check failures to original scoped authors.

Publishing this evidence does not itself reserve budget or dispatch a writer.
"""

from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import json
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


def contract_digest(contract, value, *, workflow):
    actual = workflow.guarded_sha(contract, value)
    binding = workflow.state.controller_binding.current()
    if binding is not None and Path(binding["contract_path"]) == Path(contract):
        expected = binding.get("contract_sha256")
        workflow.require(expected is not None and actual == expected, "Bound authorization contract changed")
        return expected
    return actual


def derive(contract, value, repo, path, digest, record, *, workflow, kind="autonomous-slice-failed-check-v2"):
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
    return {"schema_version": workflow.VERSION, "kind": kind,
            "run_id": value["run_id"], "repo": repo, "contract_path": str(contract),
            "contract_sha256": contract_digest(contract, value, workflow=workflow), "stage": record["stage"],
            "failed_phase": record["failed_phase"], "attribution_path": str(path), "attribution_sha256": digest,
            "previous_state_path": record["state_path"], "previous_state_sha256": record["state_sha256"],
            "schedule_path": schedule_path, "schedule_sha256": plan["schedule_sha256"],
            "user_authorization": policy["user_authorization"], "approved_at": policy["approved_at"],
            "autonomy_sha256": workflow.state.digest(policy), "start_manifest_path": source_path,
            "start_manifest_sha256": source_sha, "starting_slices": starting, "write_scopes": write_scopes,
            "recertify_slices": route["dependent_slices"], "execution_order": route["execution_order"]}


def intent_records(contract_sha, path, attribution_sha, authorization_sha):
    """Return the historical intent and the new exact-payload intent."""
    legacy = {"schema_version": 1, "contract_sha256": contract_sha,
              "authorization_path": str(path), "attribution_sha256": attribution_sha}
    bound = {**legacy, "schema_version": 2, "authorization_sha256": authorization_sha}
    return legacy, bound


def publication_paths(operations, path):
    stem = "failed-check-authorization-" + hashlib.sha256(str(path).encode()).hexdigest()
    return operations / (stem + "-boundary.json"), operations / (stem + "-intent.json")


def publication_boundary(contract_sha, path, attribution_sha, state_sha):
    return {"schema_version": 1, "contract_sha256": contract_sha, "authorization_path": str(path),
            "attribution_sha256": attribution_sha, "state_sha256": state_sha}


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
    kind = saved.get("kind")
    workflow.require(kind in {"autonomous-slice-failed-check-v1", "autonomous-slice-failed-check-v2"},
                     "Failed-check authorization version differs from its contract")
    expected = derive(contract, value, repo, saved["attribution_path"], saved["attribution_sha256"], record,
                      workflow=workflow, kind=kind)
    expected["at"] = saved.get("at")
    previous = workflow.guarded_load(record["state_path"], value)
    workflow.require(saved == expected and workflow.timestamp(previous["at"]) <= workflow.timestamp(saved["at"])
                     <= datetime.now(timezone.utc), "Failed-check authorization differs")
    operations = workflow.guarded_resolve(contract.parent.absolute(), value) / "operations"
    boundary, intent = publication_paths(operations, path)
    workflow.guard_path(boundary, value)
    workflow.guard_path(intent, value)
    legacy_intent, required_intent = intent_records(saved["contract_sha256"], path, saved["attribution_sha256"], expected_sha)
    if kind == "autonomous-slice-failed-check-v1":
        workflow.require(not workflow.guarded_exists(boundary, value),
                         "Legacy authorization conflicts with a publication boundary")
        binding_required = value.get("autonomy", {}).get("failed_check_intent_binding") is True
        if workflow.guarded_exists(intent, value):
            allowed = (required_intent,) if binding_required else (legacy_intent, required_intent)
            workflow.require(workflow.guarded_load(intent, value) in allowed,
                             "Legacy authorization conflicts with a versioned intent")
        else:
            workflow.require(not binding_required, "Legacy authorization lacks its required exact-payload intent")
    else:
        expected_boundary = publication_boundary(saved["contract_sha256"], path, saved["attribution_sha256"],
                                                 saved["previous_state_sha256"])
        workflow.require(workflow.guarded_exists(boundary, value)
                         and workflow.guarded_load(boundary, value) == expected_boundary,
                         "Failed-check authorization lacks its publication boundary")
        workflow.require(workflow.guarded_exists(intent, value) and workflow.guarded_load(intent, value) == required_intent,
                         "Failed-check authorization lacks its exact-payload intent")
    return saved


def inspect_existing(contract_path, repo, path, attribution_path, attribution_sha, *,
                     expected_contract_sha256, attribution=None):
    """Verify and sync an existing authorization; never publish or authorize a retry.

    The caller must obtain the expected hash from the original controller binding.
    Lock waits are bounded. Observation is permitted after the run deadline, but
    its result is diagnostic only and cannot extend the deadline or start a worker.
    Cooperative locks do not prevent a non-cooperating process from replacing a
    named artifact after an identity check; callers must not use this as a
    publication-durability proof until a replacement-excluding boundary exists.
    """
    attribution = attribution or load("slice_failed_check_attribution")
    workflow, journal = attribution.workflow, attribution.journal
    contract, path = Path(contract_path), Path(path)
    workflow.require(contract.is_absolute() and contract.name == "contract.json" and path.is_absolute()
                     and isinstance(expected_contract_sha256, str) and len(expected_contract_sha256) == 64
                     and all(c in "0123456789abcdef" for c in expected_contract_sha256),
                     "Invalid authorization observation binding")
    binding = workflow.state.controller_binding.current()
    if binding is not None and binding.get("inherited_policy"):
        raise ValueError("Failed-check authorization cannot yet audit inherited read exclusions")
    with workflow.state.controller_binding.scope(contract, (), expected_contract_sha256):
        # Inspect only the bound contract before validating it: validation can
        # otherwise open transitive inputs before declared exclusions are known.
        raw_contract, raw_sha = journal.read(contract)
        workflow.require(raw_sha == expected_contract_sha256, "Authorization observation contract changed")
        if workflow.state.read_policy_input(raw_contract):
            raise ValueError("Failed-check authorization cannot yet audit declared read exclusions")
        value = workflow.contract(str(contract), expected_sha256=expected_contract_sha256)
        workflow.require(repo in value["repos"], "Invalid authorization observation repository")
        locks = workflow.repo_handoffs.consumer_locks(value, repo, workflow=workflow, journal=journal)
        observation_deadline = datetime.now(timezone.utc) + timedelta(seconds=10)
        try:
            with ExitStack() as stack:
                for descriptor in journal.acquire_repository_locks(locks, deadline=observation_deadline.isoformat()):
                    stack.callback(os.close, descriptor)
                with run_lock(contract, repo, observation_deadline, workflow=workflow):
                    value = workflow.contract(str(contract), expected_sha256=expected_contract_sha256)
                    deadline = journal.autonomous_deadline(str(contract), expected_contract_sha256=expected_contract_sha256)
                    workflow.require(deadline is not None, "Autonomous deadline binding is missing")
                    workflow.guard_path(path, value)
                    workflow.require(workflow.guarded_exists(path, value), "Authorization is not present")
                    digest = workflow.guarded_sha(path, value)
                    record = verify_historical(contract, repo, path, digest, attribution=attribution)
                    workflow.require(workflow.timestamp(record["at"]) < deadline,
                                     "Authorization was recorded after the autonomous deadline")
                    workflow.require(record["attribution_path"] == str(attribution_path)
                                     and record["attribution_sha256"] == attribution_sha,
                                     "Authorization does not bind the recorded attribution")
                    operations = workflow.guarded_resolve(contract.parent.absolute(), value) / "operations"
                    _, intent = publication_paths(operations, path)
                    workflow.guard_path(intent, value)
                    intent_reference = None
                    workflow.require(workflow.guarded_exists(intent, value), "Authorization intent is missing")
                    if workflow.guarded_exists(intent, value):
                        allowed_intents = intent_records(expected_contract_sha256, path, attribution_sha, digest)
                        intended = workflow.guarded_load(intent, value)
                        workflow.require(intended in allowed_intents,
                                         "Failed-check authorization intent changed")
                        directory = stack.enter_context(journal.open_directory(operations))
                        handle = stack.enter_context(journal.open_at(directory, intent.name))
                        info = os.fstat(handle.fileno())
                        content = handle.read()
                        intent_digest = hashlib.sha256(content).hexdigest()
                        workflow.require(json.loads(content) == intended
                                         and intent_digest == workflow.guarded_sha(intent, value),
                                         "Authorization intent changed before synchronization")
                        os.fsync(handle.fileno())
                        os.fsync(directory)
                        intent_reference = (directory, handle, info, intent_digest)
                        workflow.require(workflow.guarded_sha(intent, value) == intent_digest,
                                         "Authorization intent changed during observation")
                    events = workflow.history(contract.parent / repo, value)
                    workflow.require(events and str(events[-1][1]) == record["previous_state_path"]
                                     and workflow.guarded_sha(events[-1][1], value) == record["previous_state_sha256"],
                                     "Repository changed before authorization observation")
                    previous = events[-1][2]
                    scope = sorted(set(previous.get("scope", [])) | set(previous.get("source_scope", [])))
                    workflow.fresh(value, repo, previous["source_manifest"], scope, previous.get("excludes", []))
                    for identifier, reference in record["starting_slices"].items():
                        rows = workflow.history(contract.parent / repo / "slices" / identifier, value)
                        workflow.require(rows and str(rows[-1][1]) == reference["state_path"]
                                         and workflow.guarded_sha(rows[-1][1], value) == reference["state_sha256"],
                                         "Slice changed before authorization observation")
                    directory = stack.enter_context(journal.open_directory(path.parent))
                    handle = stack.enter_context(journal.open_at(directory, path.name))
                    info = os.fstat(handle.fileno())
                    workflow.require(hashlib.sha256(handle.read()).hexdigest() == digest,
                                     "Authorization changed before synchronization")
                    os.fsync(handle.fileno())
                    os.fsync(directory)
                    parent = stack.enter_context(journal.open_directory(path.parent.parent))
                    os.fsync(parent)
                    named = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
                    named_directory = os.stat(path.parent.name, dir_fd=parent, follow_symlinks=False)
                    with journal.open_directory(path.parent.parent) as current_parent:
                        workflow.require(os.path.samestat(os.fstat(parent), os.fstat(current_parent)),
                                         "Authorization parent directory was replaced")
                    workflow.require(os.path.samestat(info, named)
                                     and os.path.samestat(os.fstat(directory), named_directory),
                                     "Authorization or its directory was replaced")
                    workflow.require(workflow.guarded_sha(path, value) == digest,
                                     "Authorization changed during observation")
                    workflow.require(os.path.samestat(info, os.stat(path.name, dir_fd=directory, follow_symlinks=False))
                                     and os.path.samestat(os.fstat(directory),
                                                         os.stat(path.parent.name, dir_fd=parent, follow_symlinks=False)),
                                     "Authorization or its directory was replaced during observation")
                    if intent_reference is not None:
                        intent_dir, intent_handle, intent_info, intent_digest = intent_reference
                        named = os.stat(intent.name, dir_fd=intent_dir, follow_symlinks=False)
                        with journal.open_directory(operations) as current_directory:
                            workflow.require(os.path.samestat(os.fstat(intent_dir), os.fstat(current_directory)),
                                             "Authorization intent directory was replaced")
                        intent_handle.seek(0)
                        workflow.require(os.path.samestat(intent_info, named)
                                         and hashlib.sha256(intent_handle.read()).hexdigest() == intent_digest
                                         and workflow.guarded_sha(intent, value) == intent_digest,
                                         "Authorization intent was replaced or changed")
                        workflow.require(os.path.samestat(intent_info,
                                                         os.stat(intent.name, dir_fd=intent_dir, follow_symlinks=False)),
                                         "Authorization intent was replaced during observation")
                    workflow.require(workflow.guarded_sha(contract, value) == expected_contract_sha256,
                                     "Contract changed during authorization observation")
                    return {"path": str(path), "sha256": digest, "attribution_path": str(attribution_path),
                            "attribution_sha256": attribution_sha, "state_path": record["previous_state_path"],
                            "state_sha256": record["previous_state_sha256"], "deadline_at": deadline.isoformat(),
                            "deadline_expired": datetime.now(timezone.utc) >= deadline,
                            "authority": "diagnostic-only"}
        except (ValueError, OSError, TypeError, KeyError) as error:
            raise PublicationUncertain(path, "Authorization could not be observed: " + str(error)) from error


def publish(project, contract_path, repo, attribution_path, attribution_sha, *, attribution=None):
    attribution = attribution or load("slice_failed_check_attribution")
    workflow, journal = attribution.workflow, attribution.journal
    project, contract = Path(project), Path(contract_path)
    binding = workflow.state.controller_binding.current()
    if binding is not None and binding.get("inherited_policy"):
        raise ValueError("Failed-check authorization cannot yet audit inherited read exclusions")
    workflow.require(project.is_absolute() and contract.is_absolute() and contract.name == "contract.json",
                     "Invalid failed-check authorization contract")
    raw_contract, expected_sha = journal.read(contract)
    if workflow.state.read_policy_input(raw_contract):
        raise ValueError("Failed-check authorization cannot yet audit declared read exclusions")
    # Bind the exact contract used to select locks across the complete audit,
    # including transitive helper calls that reload it.
    with workflow.state.controller_binding.scope(contract, (), expected_sha):
        return _publish(project, contract, repo, attribution_path, attribution_sha, attribution=attribution)


def _publish(project, contract, repo, attribution_path, attribution_sha, *, attribution):
    workflow, journal = attribution.workflow, attribution.journal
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
            boundary_path, intent_path = publication_paths(operations, path)
            workflow.guard_path(boundary_path, value)
            workflow.guard_path(intent_path, value)
            payload = (json.dumps(result, sort_keys=True, ensure_ascii=True) + "\n").encode()
            selected_sha = contract_digest(contract, value, workflow=workflow)
            legacy, intended = intent_records(selected_sha, path, attribution_sha,
                                               hashlib.sha256(payload).hexdigest())
            boundary = publication_boundary(selected_sha, path, attribution_sha, record["state_sha256"])
            require_payload_hash = False
            try:
                boundary_exists = workflow.guarded_exists(boundary_path, value)
                intent_exists = workflow.guarded_exists(intent_path, value)
                if boundary_exists:
                    workflow.require(workflow.guarded_load(boundary_path, value) == boundary,
                                     "Authorization publication boundary changed")
                    if not intent_exists:
                        raise PublicationUncertain(path, "Authorization publication boundary exists but its intent is missing")
                elif existing or intent_exists:
                    raise PublicationUncertain(path, "Authorization publication boundary is missing")
                else:
                    journal.publish(boundary_path, boundary, policy_contract=str(contract), before_link=check_deadline)
                if intent_exists:
                    saved_intent = workflow.guarded_load(intent_path, value)
                    if not existing:
                        raise PublicationUncertain(path, "Authorization intent exists but its publication is not confirmed")
                    if saved_intent == legacy:
                        reason = ("Contract requires a version 2 authorization intent"
                                  if value.get("autonomy", {}).get("failed_check_intent_binding") is True
                                  else "Legacy authorization intent lacks independent version provenance")
                        raise PublicationUncertain(path, reason)
                    workflow.require(saved_intent == intended, "Failed-check authorization intent changed")
                    require_payload_hash = True
                    # The link may be visible even when the previous directory
                    # sync failed. Confirm the intent before accepting the result.
                    with journal.open_directory(intent_path.parent) as parent:
                        os.fsync(parent)
                elif not existing:
                    journal.publish(intent_path, intended, policy_contract=str(contract), before_link=check_deadline)
                    require_payload_hash = True
                else:
                    raise PublicationUncertain(path, "Authorization intent is missing")
                intent_dir = stack.enter_context(journal.open_directory(operations))
                intent_file = stack.enter_context(journal.open_at(intent_dir, intent_path.name))
                intent_info = os.fstat(intent_file.fileno())
                intent_bytes = intent_file.read()
                intent_sha = hashlib.sha256(intent_bytes).hexdigest()
                workflow.require(json.loads(intent_bytes) == intended
                                 and workflow.guarded_sha(intent_path, value) == intent_sha,
                                 "Authorization intent changed before publication")
                os.fsync(intent_file.fileno())
                os.fsync(intent_dir)
                boundary_file = stack.enter_context(journal.open_at(intent_dir, boundary_path.name))
                boundary_info = os.fstat(boundary_file.fileno())
                boundary_bytes = boundary_file.read()
                boundary_sha = hashlib.sha256(boundary_bytes).hexdigest()
                workflow.require(json.loads(boundary_bytes) == boundary
                                 and workflow.guarded_sha(boundary_path, value) == boundary_sha,
                                 "Authorization publication boundary changed")
                os.fsync(boundary_file.fileno())
                os.fsync(intent_dir)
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
                auth_dir = stack.enter_context(journal.open_directory(path.parent))
                auth_file = stack.enter_context(journal.open_at(auth_dir, path.name))
                auth_info = os.fstat(auth_file.fileno())
                auth_bytes = auth_file.read()
                workflow.require(hashlib.sha256(auth_bytes).hexdigest() == intended["authorization_sha256"],
                                 "Authorization bytes differ from the recorded intent")
                os.fsync(auth_file.fileno())
                os.fsync(auth_dir)
                digest = workflow.guarded_sha(path, value)
                workflow.require(not require_payload_hash or digest == intended["authorization_sha256"],
                                 "Authorization bytes differ from the recorded intent")
                verify_historical(contract, repo, path, digest, attribution=attribution)
                auth_file.seek(0)
                workflow.require(os.path.samestat(auth_info, os.stat(path.name, dir_fd=auth_dir, follow_symlinks=False))
                                 and hashlib.sha256(auth_file.read()).hexdigest() == digest,
                                 "Authorization was replaced during publication")
                intent_file.seek(0)
                workflow.require(os.path.samestat(intent_info,
                                 os.stat(intent_path.name, dir_fd=intent_dir, follow_symlinks=False))
                                 and hashlib.sha256(intent_file.read()).hexdigest() == intent_sha
                                 and workflow.guarded_sha(intent_path, value) == intent_sha,
                                 "Authorization intent was replaced during publication")
                boundary_file.seek(0)
                workflow.require(os.path.samestat(boundary_info,
                                 os.stat(boundary_path.name, dir_fd=intent_dir, follow_symlinks=False))
                                 and hashlib.sha256(boundary_file.read()).hexdigest() == boundary_sha
                                 and workflow.guarded_sha(boundary_path, value) == boundary_sha,
                                 "Authorization publication boundary was replaced")
            except (ValueError, OSError, TypeError, KeyError) as error:
                raise PublicationUncertain(path, "Published authorization could not be verified: " + str(error)) from error
            return {"status": "authorized", "path": str(path), "sha256": digest, "record": result}
