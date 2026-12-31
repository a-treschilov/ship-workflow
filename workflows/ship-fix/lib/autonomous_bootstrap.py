"""Detach and reconcile the proposal-to-controller bootstrap."""

from datetime import datetime, timedelta, timezone
from functools import lru_cache
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import threading
import time


def load(name, path=None):
    spec = importlib.util.spec_from_file_location("ship_bootstrap_" + name, path or Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class BootstrapReceiptError(ValueError):
    """The selected target could not be recorded safely before controller control."""


class BootstrapTargetMismatch(ValueError):
    """The captured target receipt does not match the caller's selection."""


planner = load("autonomous_planner")
preintent_retry = load("bootstrap_preintent_retry")
state, journal = planner.state, planner.journal


@lru_cache(maxsize=1)
def supervisor_module(loader):
    """Reuse code within this process; every status call still reads live state."""
    return loader("autonomous_supervisor")


def guard_helper_imports(policies):
    """Guard helper trees and every immediate module target before loading."""
    for directory in (Path(__file__).parent, Path(__file__).parent.parent / "scripts"):
        state.guard_excluded_paths(directory, policies, scope=True, pinned=bool(policies))
        if policies:
            with os.scandir(directory) as entries:
                names = [entry.name for entry in entries if entry.name.endswith(".py")]
            for name in names:
                path = directory / name
                state.guard_excluded_paths(path, policies, pinned=True)
                if stat.S_ISLNK(os.lstat(path).st_mode):
                    raise ValueError("Symlinked helper modules require reconciliation")


def _controller_result(project, workflow, recorded, policies, *, expected_config_sha256=None):
    """Refresh a bootstrap result from its actual controller, without restarting it."""
    contract = Path(recorded.get("contract_path", ""))
    if (not contract.is_absolute() or ".." in contract.parts or contract.name != "contract.json"
            or contract.parent.parent != project / "plans" / ("." + workflow + "-runs")):
        raise ValueError("Bootstrap returned an invalid controller contract")
    receipt = recorded.get("bootstrap_target_receipt")
    state.guard_excluded_paths(contract, policies, pinned=bool(policies))
    with journal.open_regular(contract) as handle:
        raw_contract = handle.read()
    selected_sha = hashlib.sha256(raw_contract).hexdigest()
    if receipt is not None and (not isinstance(receipt, dict) or selected_sha != receipt.get("contract_sha256")):
        raise ValueError("Bootstrap target contract changed")
    contract_value = json.loads(raw_contract)
    if not isinstance(contract_value, dict):
        raise ValueError("Invalid bootstrap target contract")
    policies = (*policies, *state.read_policy_input(contract_value))
    state.guard_excluded_paths(contract, policies, pinned=bool(policies))
    with state.controller_binding.scope(contract, policies, selected_sha):
        return _controller_result_bound(project, workflow, recorded, policies, contract, receipt, selected_sha,
                                        expected_config_sha256=expected_config_sha256)


def _controller_result_bound(project, workflow, recorded, policies, contract, receipt, selected_sha, *,
                             expected_config_sha256=None):
    operations = contract.parent / "operations"
    names = ("supervisor.lock", "supervisor-control.lock", "supervisor-request.lock", "supervisor-guard.lock",
             "supervisor-guard-binding.json", "supervisor-stop.json", "supervisor-status.json",
             "supervisor-config.json", "supervisor-stderr", "scheduler-start.json")
    for path in (contract, operations, *(operations / name for name in names)):
        state.guard_excluded_paths(path, policies, pinned=bool(policies))
    # Supervisor loading transitively imports helpers from both directories.
    # Reject any excluded subtree before invoking its loader.
    guard_helper_imports(policies)
    if journal.file_sha256(contract) != selected_sha:
        raise ValueError("Bootstrap target contract changed")
    try:
        supervisor = supervisor_module(load)
    except (ImportError, SyntaxError) as error:
        raise ValueError("Cannot load controller observation helpers: " + str(error)) from error
    options = {"inherited_policy": policies} if policies else {}
    if expected_config_sha256 is not None:
        options["expected_config_sha256"] = expected_config_sha256
    current = supervisor.status(contract, **options)
    if current.get("status") == "completed":
        binding = {"inherited_policy": policies, "expected_sha256": selected_sha}
        value = supervisor.workflow.contract(str(contract), **binding)
        completion_binding = {"inherited_policy": policies, "expected_contract_sha256": selected_sha}
        checked = supervisor.schedule.completion_status(contract, value, **completion_binding)
        current = ({**current, **checked} if checked.get("status") == "completed" else
                   {**checked, "last_result": current, "completion_revalidation": True})
        try:
            diagnosis = supervisor.load("status_diagnosis")
            current = diagnosis.attach_budget(current, str(contract), supervisor.workflow, supervisor.journal, supervisor.runtime)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, ImportError, SyntaxError) as error:
            return {"status": "uncertain", "stage": "bootstrap", "contract_path": str(contract),
                    "reason": "Controller diagnosis requires reconciliation: " + str(error),
                    "reconciliation_required": True, "last_result": current, "controller_observation": current,
                    "controller_observation_error": str(error), "controller_contract_sha256": selected_sha,
                    **{key: recorded[key] for key in ("bootstrap_target_receipt", "bootstrap_response", "preparation_status")
                       if key in recorded}}
    if journal.file_sha256(contract) != selected_sha:
        raise ValueError("Bootstrap target contract changed during observation")
    result = {**current, "contract_path": str(contract)}
    response = recorded.get("bootstrap_response")
    if (isinstance(response, dict) and response.get("status") == "completed"
            and current.get("status") != "completed"):
        result = {"status": "running" if current.get("status") in {"running", "stopping"} else "uncertain",
                  "stage": "bootstrap", "contract_path": str(contract), "reconciliation_required": True,
                  "reason": "Completed bootstrap response conflicts with controller observation", "controller_observation": current}
    elif current.get("status") == "not-started" and receipt is not None and response is None:
        result = {"status": "uncertain", "stage": "bootstrap", "contract_path": str(contract), "reconciliation_required": True,
                  "reason": "Bootstrap ended without a final response before controller start was observed",
                  "controller_observation": current}
    elif (current.get("status") == "not-started" and isinstance(response, dict)
          and response.get("status") in {"running", "completed"}):
        result = {"status": "uncertain", "stage": "bootstrap", "contract_path": str(contract), "reconciliation_required": True,
                  "reason": "Bootstrap response conflicts with controller observation", "controller_observation": current}
    elif (current.get("status") == "not-started" and isinstance(response, dict)
            and response.get("status") not in {"not-started", "running", "completed"}):
        result = {**response, "contract_path": str(contract), "controller_observation": current}
    if "preparation_status" in recorded:
        result["preparation_status"] = recorded["preparation_status"]
    for key in ("bootstrap_target_receipt", "bootstrap_response"):
        if key in recorded:
            result[key] = recorded[key]
    if isinstance(response, dict) and response.get("status") == "running" and receipt is not None:
        config_sha = response.get("controller_config_sha256")
        if config_sha is not None:
            if (not isinstance(config_sha, str) or re.fullmatch(r"[0-9a-f]{64}", config_sha) is None
                    or response.get("contract_path") != str(contract)):
                raise ValueError("Bootstrap response has an invalid controller configuration binding")
            config_path = operations / "supervisor-config.json"
            state.guard_excluded_paths(config_path, policies, pinned=bool(policies))
            configuration, actual = journal.read(config_path)
            if (actual != config_sha or not isinstance(configuration, dict)
                    or configuration.get("contract_path") != str(contract)
                    or configuration.get("contract_sha256") != selected_sha):
                raise ValueError("Bootstrap controller configuration differs from its start response")
            result["controller_config_sha256"] = config_sha
            result["controller_config_sha256_source"] = "bootstrap-response"
    result["controller_contract_sha256"] = selected_sha
    return result


def require_selected_receipt(receipt, expected_target):
    """Check a caller-selected target before opening its contract."""
    if expected_target is None:
        return
    if (not isinstance(receipt, dict) or receipt.get("event") != "bootstrap-target"
            or receipt.get("contract_path") != expected_target[0]
            or receipt.get("contract_sha256") != expected_target[1]):
        raise BootstrapTargetMismatch("Bootstrap target receipt does not match the caller selection")


def controller_result(project, workflow, recorded, policies, *, expected_target=None, expected_config_sha256=None):
    try:
        require_selected_receipt(recorded.get("bootstrap_target_receipt"), expected_target)
        if expected_target is not None and recorded.get("contract_path") != expected_target[0]:
            raise ValueError("Bootstrap response does not match the caller selection")
        if expected_config_sha256 is not None and expected_target is None:
            raise ValueError("An independently selected target is required for the controller configuration hash")
        return _controller_result(project, workflow, recorded, policies, expected_config_sha256=expected_config_sha256)
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
        return {"status": "uncertain", "stage": "bootstrap", "contract_path": recorded.get("contract_path"),
                "reason": "Controller observation requires reconciliation: " + str(error),
                "reconciliation_required": True, "bootstrap_observation": recorded,
                "controller_observation_error": str(error)}


def decode_result(raw, config, policies, *, expected_target=None):
    """Decode only output whose bytes the caller has already authenticated."""
    state.guard_excluded_paths(Path(__file__).with_name("bootstrap_receipt.py"), policies, pinned=bool(policies))
    parsed = load("bootstrap_receipt").decode(raw, config)
    receipt, response = parsed["receipt"], parsed["response"]
    require_selected_receipt(receipt, expected_target)
    if receipt is None:
        return response
    contract = Path(receipt["contract_path"])
    state.guard_excluded_paths(contract, policies, pinned=bool(policies))
    if journal.file_sha256(contract) != receipt["contract_sha256"]:
        raise ValueError("Bootstrap target contract changed")
    if response is None or response.get("contract_path") is None:
        result = {"status": "target-selected", "contract_path": str(contract),
                  "preparation_status": receipt["preparation_status"]}
        if response is not None:
            result["bootstrap_response"] = response
    else:
        result = {**response}
        if result.get("preparation_status") not in (None, receipt["preparation_status"]):
            raise ValueError("Bootstrap preparation differs from target receipt")
        result["preparation_status"] = receipt["preparation_status"]
        result["bootstrap_response"] = response
    result["bootstrap_target_receipt"] = receipt
    return result


def recovered_result(directory, identifier, observation, config, policies, *, expected_target=None):
    """Recover a complete bootstrap response after a confirmed process exit."""
    process = observation.get("process", {})
    if observation.get("status") != "uncertain" or process.get("status") != "exited":
        return None
    with journal.open_regular(directory / (identifier + "-stdout")) as handle:
        output = handle.read()
    expected_stdout = process.get("stdout_sha256")
    expected_stderr = process.get("stderr_sha256")
    if (not isinstance(expected_stdout, str) or hashlib.sha256(output).hexdigest() != expected_stdout
            or not isinstance(expected_stderr, str)
            or journal.file_sha256(directory / (identifier + "-stderr")) != expected_stderr):
        raise ValueError("Bootstrap output changed after process exit")
    try:
        result = decode_result(output, config, policies, **({"expected_target": expected_target} if expected_target is not None else {}))
    except BootstrapTargetMismatch:
        raise
    except (OSError, ValueError, TypeError, UnicodeError):
        return None
    if not isinstance(result, dict) or not isinstance(result.get("status"), str):
        return None
    return result


def operation_remnants(directory, identifier, policies):
    return any(state.guarded_exists(directory / (identifier + suffix), policies)
               for suffix in ("-result.json", "-process.json", "-process-end.json", "-stdout", "-stderr"))


def preintent_reconcilable(directory, identifier, project, payload, locks, deadline, policies):
    """Observe retirement prerequisites while holding the existing operation lock."""
    lock = directory / (identifier + ".lock")
    state.guard_excluded_paths(lock, policies, pinned=bool(policies))
    try:
        with journal.open_directory(directory) as parent:
            fd = os.open(lock.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent)
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                if journal._inspect_at(parent, identifier).get("status") != "absent":
                    return False
                preintent_retry.decision(directory, identifier, None, project, payload, locks, deadline,
                                         policies=policies, state=state, journal=journal)
                return True
            finally:
                os.close(fd)
    except (OSError, ValueError, TypeError):
        return False


def later_attempt_exists(directory, number, policies):
    """Find recorded later work without launching or retiring any operation."""
    for following in range(number + 1, 5):
        identifier = "bootstrap-" + str(following)
        marker, diagnostic, launch, _ = preintent_retry.paths(directory, identifier)
        for path in (marker, diagnostic, launch, *(directory / (identifier + suffix) for suffix in
                     (".lock", "-intent.json", "-result.json", "-process.json", "-process-end.json",
                      "-stdout", "-stderr"))):
            state.guard_excluded_paths(path, policies, pinned=bool(policies))
        if (state.guarded_exists(marker, policies) or state.guarded_exists(diagnostic, policies)
                or state.guarded_exists(launch, policies) or operation_remnants(directory, identifier, policies)
                or journal.inspect(directory, identifier)["status"] != "absent"):
            return True
    return False


def original_request_config(project, config, observed, locks):
    """Recover the configuration actually bound to the operation request."""
    intent = observed.get("intent")
    if not isinstance(intent, dict):
        return None
    argv, original_deadline = intent.get("argv"), intent.get("deadline")
    if (not isinstance(argv, list) or len(argv) != 5 or not isinstance(argv[0], str)
            or not Path(argv[0]).is_absolute() or argv[1:] != ["-I", "-B", str(Path(__file__).resolve()), "--worker"]):
        return None
    try:
        parsed = journal.parse_deadline(original_deadline)
        candidates = []
        if parsed is None:
            candidates.append({key: value for key, value in config.items()
                               if key not in {"bootstrap_started_at", "bootstrap_deadline_at"}})
        else:
            candidates.append({**config, "bootstrap_deadline_at": original_deadline})
            candidates.append({**candidates[-1], "bootstrap_started_at": (parsed - timedelta(days=1)).isoformat()})
        for candidate in candidates:
            payload = json.dumps(candidate, sort_keys=True, ensure_ascii=True)
            try:
                journal.require_same_request(intent, argv, project, payload, locks, None, original_deadline)
            except ValueError:
                continue
            return candidate
        return None
    except (ValueError, TypeError, AttributeError, OverflowError):
        return None


def original_request_matches(project, config, observed, locks):
    return original_request_config(project, config, observed, locks) is not None


def controller_from_invalid_binding(project, directory, config, identifier, observed, locks, policies, *, expected_target=None,
                                    expected_config_sha256=None):
    """Use a completed response only when its original bootstrap request can be reconstructed."""
    target_args = {"expected_target": expected_target} if expected_target is not None else {}
    original_config = original_request_config(project, config, observed, locks)
    if original_config is None:
        return None
    try:
        if observed.get("status") == "finished":
            result = observed.get("result")
            if not isinstance(result, dict) or type(result.get("exit_code")) is not int:
                return None
            with journal.open_regular(directory / (identifier + "-stdout")) as handle:
                raw = handle.read()
            if hashlib.sha256(raw).hexdigest() != result.get("stdout_sha256"):
                return None
            recorded = decode_result(raw, original_config, policies, **target_args)
        elif observed.get("status") == "uncertain" and observed.get("process", {}).get("status") == "exited":
            recorded = recovered_result(directory, identifier, observed, original_config, policies, **target_args)
        else:
            return None
        if not isinstance(recorded, dict) or not isinstance(recorded.get("contract_path"), str):
            return None
        options = dict(target_args)
        if expected_config_sha256 is not None:
            options["expected_config_sha256"] = expected_config_sha256
        return controller_result(project, config["workflow"], recorded, policies, **options)
    except BootstrapTargetMismatch:
        raise
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return None


def status(project_root, bootstrap_dir, repositories, read_policy, *, expected_target=None, expected_config_sha256=None):
    """Observe an existing bootstrap without rereading or creating its source input."""
    project, directory = Path(project_root), Path(bootstrap_dir)
    target_args = {"expected_target": expected_target} if expected_target is not None else {}
    controller_args = dict(target_args)
    if expected_config_sha256 is not None:
        if (expected_target is None or not isinstance(expected_config_sha256, str)
                or re.fullmatch(r"[0-9a-f]{64}", expected_config_sha256) is None):
            raise ValueError("Invalid caller-selected controller configuration hash")
        controller_args["expected_config_sha256"] = expected_config_sha256
    if expected_target is not None:
        if (not isinstance(expected_target, tuple) or len(expected_target) != 2
                or not isinstance(expected_target[0], str) or not Path(expected_target[0]).is_absolute()
                or ".." in Path(expected_target[0]).parts or Path(expected_target[0]).name != "contract.json"
                or not isinstance(expected_target[1], str) or not re.fullmatch(r"[0-9a-f]{64}", expected_target[1])):
            raise ValueError("Invalid caller-selected bootstrap target")
    if (not project.is_absolute() or not directory.is_absolute() or ".." in project.parts or ".." in directory.parts
            or directory.parent != project / "plans/.bootstrap-operations"
            or not re.fullmatch(r"[0-9a-f]{64}", directory.name)):
        raise ValueError("Invalid bootstrap directory")
    if (not isinstance(repositories, list) or not repositories or not isinstance(read_policy, dict)
            or set(read_policy) != {"read_excludes", "inherited_read_policy"}):
        raise ValueError("Explicit repositories and read policy are required")
    roots = {}
    for item in repositories:
        if not isinstance(item, dict) or set(item) != {"id", "path"} or not isinstance(item.get("path"), str):
            raise ValueError("Invalid repository mapping")
        name, root = state.relative_path(item["id"]), Path(item["path"])
        if name in roots or not root.is_absolute() or ".." in root.parts:
            raise ValueError("Invalid repository mapping")
        roots[name] = str(root)
    policy_input = {"repo_paths": roots, "read_excludes": read_policy["read_excludes"]}
    if read_policy["inherited_read_policy"] is not None:
        policy_input["inherited_read_policy"] = read_policy["inherited_read_policy"]
    policies = state.read_policy_input(policy_input)
    state.guard_excluded_paths(directory, policies, scope=True, pinned=bool(policies))
    state.guard_excluded_paths(project, policies, pinned=bool(policies))
    state.guard_excluded_paths(Path("/tmp"), policies, pinned=bool(policies))
    state.guard_excluded_paths(Path(__file__).resolve(), policies, pinned=bool(policies))
    config, _ = journal.read(directory / "bootstrap-config.json")
    if (not isinstance(config, dict) or config.get("schema_version") != 1 or config.get("project") != str(project)
            or config.get("workflow") not in {"ship", "fix"} or config.get("read_policy") != read_policy
            or not isinstance(config.get("repositories"), list)):
        raise ValueError("Bootstrap configuration differs from the caller's policy")
    def normalized(items):
        result = {}
        for item in items:
            if not isinstance(item, dict) or set(item) != {"id", "path"} or not isinstance(item.get("path"), str):
                raise ValueError("Invalid bootstrap repository mapping")
            name, path = state.relative_path(item["id"]), Path(item["path"])
            if name in result or not path.is_absolute() or ".." in path.parts:
                raise ValueError("Invalid bootstrap repository mapping")
            path = state.guard_excluded_paths(path, policies, pinned=bool(policies))
            result[name] = str(path if policies else path.resolve())
        return result
    if normalized(config["repositories"]) != normalized(repositories):
        raise ValueError("Bootstrap repository mapping differs from the caller's mapping")
    payload = json.dumps(config, sort_keys=True, ensure_ascii=True)
    locks = journal.repository_locks.paths([str(project)], write=False)
    for lock in locks:
        state.guard_excluded_paths(Path(lock["path"]), policies, pinned=bool(policies))
    deadline = config.get("bootstrap_deadline_at")
    deadline_field = {"bootstrap_deadline_at": deadline} if deadline is not None else {}
    def reconcile_invalid_binding(evidence_error=None, *, binding_invalid=True):
        # Unverifiable bindings cannot authorize a retry, but existing work
        # must still be observed rather than repeated.
        recovered_controller, conflicting = None, False
        controller_observations, live = [], []
        unresolved = [evidence_error] if evidence_error else []
        missing_attempts = []
        audit_error = "Bootstrap deadline or operation binding cannot be verified"
        audit_fields = {"deadline_audit_error": audit_error} if binding_invalid else {}
        for number in range(1, 5):
            identifier = "bootstrap-" + str(number)
            for suffix in (".lock", "-intent.json", "-result.json", "-process.json", "-process-end.json", "-stdout", "-stderr"):
                state.guard_excluded_paths(directory / (identifier + suffix), policies, pinned=bool(policies))
            try:
                observed = journal.inspect(directory, identifier)
            except (OSError, ValueError, TypeError) as error:
                unresolved.extend({"operation": item, "error": "Earlier bootstrap attempt is missing"}
                                  for item in missing_attempts)
                missing_attempts.clear()
                unresolved.append({"operation": identifier, "error": str(error)})
                continue
            marker, diagnostic, launch, _ = preintent_retry.paths(directory, identifier)
            for path in (marker, diagnostic, launch):
                state.guard_excluded_paths(path, policies, pinned=bool(policies))
            artifacts = any(state.guarded_exists(path, policies) for path in (marker, diagnostic, launch))
            remnants = observed.get("status") == "absent" and operation_remnants(directory, identifier, policies)
            if observed.get("status") == "absent" and not artifacts and not remnants:
                missing_attempts.append(identifier)
                continue
            unresolved.extend({"operation": item, "error": "Earlier bootstrap attempt is missing"}
                              for item in missing_attempts)
            missing_attempts.clear()
            if observed.get("status") != "absent" and state.guarded_exists(marker, policies):
                unresolved.append({"operation": identifier, "error": "Retired bootstrap has an operation record"})
            if observed.get("status") == "running":
                live.append((identifier, observed))
                unresolved.append({"operation": identifier, "observation": observed})
                continue
            if observed.get("status") == "absent":
                if remnants:
                    unresolved.append({"operation": identifier, "error": "Bootstrap operation artifacts have no intent"})
                if artifacts:
                    try:
                        preintent_retry.validate(directory, identifier, None, project, payload, locks, deadline,
                                                  policies=policies, state=state, journal=journal)
                    except BlockingIOError:
                        current = {"status": "running"}
                        live.append((identifier, current))
                        unresolved.append({"operation": identifier, "observation": current})
                    except (OSError, ValueError, TypeError) as error:
                        item = {"operation": identifier, "error": str(error)}
                        if state.guarded_exists(launch, policies):
                            item["observation"] = {"status": "uncertain", "process": {"status": "unconfirmed"}}
                        unresolved.append(item)
                continue
            if not binding_invalid:
                try:
                    intent = observed.get("intent")
                    argv = intent.get("argv") if isinstance(intent, dict) else None
                    if (not isinstance(argv, list) or len(argv) != 5 or not isinstance(argv[0], str)
                            or not Path(argv[0]).is_absolute()
                            or argv[1:] != ["-I", "-B", str(Path(__file__).resolve()), "--worker"]):
                        raise ValueError("Invalid bootstrap operation command")
                    journal.require_same_request(intent, argv, project, payload, locks, None, deadline)
                except (ValueError, KeyError, TypeError) as error:
                    audit_fields = {"deadline_audit_error": audit_error}
                    unresolved.append({"operation": identifier, "error": str(error)})
            if observed.get("status") == "uncertain" and observed.get("process", {}).get("status") != "exited":
                unresolved.append({"operation": identifier, "observation": observed})
                continue
            failed = (observed.get("status") == "finished" and isinstance(observed.get("result"), dict)
                      and type(observed["result"].get("exit_code")) is int
                      and observed["result"]["exit_code"] != 0
                      and original_request_matches(project, config, observed, locks))
            if failed:
                unresolved.append({"operation": identifier, "observation": observed,
                                   "error": "Failed bootstrap may have started a controller"})
            try:
                current = controller_from_invalid_binding(project, directory, config, identifier, observed, locks, policies, **controller_args)
            except BootstrapTargetMismatch as error:
                unresolved.append({"operation": identifier, "observation": observed, "error": str(error)})
                continue
            if current is not None:
                controller_observations.append({"operation": identifier, "controller": current})
                if current.get("reconciliation_required"):
                    unresolved.append({"operation": identifier, "error": current.get("reason", "Controller observation requires reconciliation"),
                                       "observation": observed})
                if recovered_controller is not None:
                    left, right = recovered_controller.get("contract_path"), current.get("contract_path")
                    if ((isinstance(left, str) and isinstance(right, str) and left != right)
                            or (not isinstance(left, str) or not isinstance(right, str)) and current != recovered_controller
                            or current.get("status") != recovered_controller.get("status")
                            or (current.get("status") == "blocked"
                                and current.get("reason") != recovered_controller.get("reason"))):
                        conflicting = True
                recovered_controller = current
            elif observed.get("status") != "absent" and not failed:
                unresolved.append({"operation": identifier, "observation": observed})
        if live:
            identifier, observed = live[0]
            return {"status": "running", "stage": "bootstrap", "bootstrap_dir": str(directory),
                    "phase_id": identifier,
                    "reason": audit_error if binding_invalid else "Bootstrap operation history requires reconciliation",
                    "observation": observed, "unresolved_operations": unresolved,
                    **({"controller_observations": controller_observations} if controller_observations else {}),
                    **audit_fields, **deadline_field}
        active_controller = next((item["controller"] for item in controller_observations
                                  if item["controller"].get("status") in {"running", "stopping"}), None)
        if active_controller is None:
            active_controller = next((item["controller"] for item in controller_observations
                                      if item["controller"].get("status") == "uncertain"), None)
        if conflicting:
            return {"status": "running" if active_controller and active_controller.get("status") in {"running", "stopping"} else "uncertain",
                    "stage": "bootstrap", "bootstrap_dir": str(directory),
                    "reason": "Conflicting bootstrap controller observations",
                    "controller_observations": controller_observations,
                    "unresolved_operations": unresolved,
                    "reconciliation_required": not active_controller or active_controller.get("status") not in {"running", "stopping"},
                    **audit_fields, **deadline_field}
        if unresolved and active_controller is not None:
            return {**active_controller, "bootstrap_dir": str(directory), "unresolved_operations": unresolved,
                    "controller_observations": controller_observations,
                    **audit_fields, **deadline_field}
        if unresolved:
            reason = (unresolved[0].get("error") if len(unresolved) == 1 and
                      unresolved[0].get("error") == "Failed bootstrap may have started a controller"
                      else "Bootstrap operations require reconciliation")
            return {"status": "uncertain", "stage": "bootstrap", "bootstrap_dir": str(directory),
                    "reason": reason, "unresolved_operations": unresolved,
                    **({"phase_id": unresolved[0]["operation"]} if len(unresolved) == 1 and "operation" in unresolved[0] else {}),
                    "reconciliation_required": True,
                    **({"controller_observations": controller_observations} if controller_observations else {}),
                    **audit_fields, **deadline_field}
        if recovered_controller is not None:
            return {**recovered_controller, "bootstrap_dir": str(directory),
                    **audit_fields, **deadline_field}
        return {"status": "uncertain", "stage": "bootstrap", "bootstrap_dir": str(directory),
                "reason": "Bootstrap binding or controller state requires reconciliation",
                **audit_fields, "reconciliation_required": True, **deadline_field}

    protocol = config.get("target_receipt_protocol")
    if protocol is not None and (type(protocol) is not int or protocol != 1):
        return reconcile_invalid_binding({"operation": "bootstrap-config", "error": "Unsupported bootstrap target receipt protocol"})
    try:
        deadline_time = journal.parse_deadline(deadline)
        started = config.get("bootstrap_started_at")
        if started is not None or deadline is not None:
            start_time = journal.parse_deadline(started)
            if (start_time is None or deadline_time is None or start_time > datetime.now(timezone.utc)
                    or deadline_time != start_time + timedelta(days=1)):
                raise ValueError("Invalid bootstrap deadline binding")
        else:
            if "bootstrap_started_at" in config or "bootstrap_deadline_at" in config:
                raise ValueError("Invalid bootstrap deadline binding")
            legacy = False
            for number in range(1, 5):
                identifier = "bootstrap-" + str(number)
                _, _, launch, _ = preintent_retry.paths(directory, identifier)
                state.guard_excluded_paths(launch, policies, pinned=bool(policies))
                if state.guarded_exists(launch, policies):
                    try:
                        preintent_retry.validate_launch(directory, identifier, None, project, payload, locks, None,
                                                        policies=policies, state=state, journal=journal)
                    except (ValueError, OSError, TypeError):
                        continue
                    legacy = True
                    break
            if not legacy:
                raise ValueError("Unverified legacy bootstrap deadline binding")
    except (ValueError, TypeError, AttributeError, OverflowError):
        return reconcile_invalid_binding()

    def running_or_reconcile(identifier, number, **extra):
        try:
            if later_attempt_exists(directory, number, policies):
                return reconcile_invalid_binding(binding_invalid=False)
        except (OSError, ValueError, TypeError) as error:
            return reconcile_invalid_binding({"operation": identifier, "error": str(error)}, binding_invalid=False)
        return {"status": "running", "stage": "bootstrap", "bootstrap_dir": str(directory),
                "phase_id": identifier, **extra, **deadline_field}

    earlier_exited = None
    for number in range(1, 5):
        identifier = "bootstrap-" + str(number)
        marker, diagnostic, launch, _ = preintent_retry.paths(directory, identifier)
        state.guard_excluded_paths(marker, policies, pinned=bool(policies))
        state.guard_excluded_paths(diagnostic, policies, pinned=bool(policies))
        state.guard_excluded_paths(launch, policies, pinned=bool(policies))
        if state.guarded_exists(marker, policies):
            try:
                preintent_retry.validate(directory, identifier, None, project, payload, locks, deadline,
                                          policies=policies, state=state, journal=journal)
            except BlockingIOError:
                if earlier_exited is not None:
                    return reconcile_invalid_binding(binding_invalid=False)
                return running_or_reconcile(identifier, number)
            except (ValueError, OSError, TypeError) as error:
                return reconcile_invalid_binding({"operation": identifier, "error": str(error)})
            continue
        try:
            observed = journal.inspect(directory, identifier)
        except (OSError, ValueError, TypeError):
            return reconcile_invalid_binding()
        if earlier_exited is not None and observed.get("status") != "absent":
            return reconcile_invalid_binding(binding_invalid=False)
        if observed["status"] == "absent":
            try:
                if operation_remnants(directory, identifier, policies) or later_attempt_exists(directory, number, policies):
                    return reconcile_invalid_binding(binding_invalid=False)
            except (OSError, ValueError, TypeError):
                return reconcile_invalid_binding()
            if earlier_exited is not None:
                return reconcile_invalid_binding(binding_invalid=False)
            if state.guarded_exists(diagnostic, policies):
                with journal.open_regular(diagnostic) as handle:
                    error = handle.read().decode("utf-8", errors="replace")
                if error:
                    missing_launch = not state.guarded_exists(launch, policies)
                    if not missing_launch and preintent_reconcilable(directory, identifier, project, payload, locks,
                                                                      deadline, policies):
                        if deadline_time is not None and datetime.now(timezone.utc) >= deadline_time:
                            return {"status": "blocked", "stage": "bootstrap", "bootstrap_dir": str(directory),
                                    "reason": "Autonomous bootstrap deadline reached", "diagnostic_path": str(diagnostic),
                                    **deadline_field}
                        return {"status": "interrupted", "stage": "bootstrap", "bootstrap_dir": str(directory),
                                "reason": "Bootstrap worker can be reconciled under its operation lock",
                                "phase_id": identifier, "diagnostic_path": str(diagnostic), **deadline_field}
                    if missing_launch:
                        lock = directory / (identifier + ".lock")
                        state.guard_excluded_paths(lock, policies, pinned=bool(policies))
                        try:
                            current = journal.inspect(directory, identifier)
                            if current.get("status") == "running":
                                return running_or_reconcile(identifier, number, diagnostic_path=str(diagnostic))
                            if not state.guarded_exists(lock, policies) or current.get("status") != "absent":
                                missing_launch = False
                        except (OSError, ValueError, TypeError):
                            missing_launch = False
                    return {"status": "uncertain", "stage": "bootstrap", "bootstrap_dir": str(directory),
                            "reason": "Bootstrap worker outcome requires reconciliation", "phase_id": identifier,
                            "diagnostic_path": str(diagnostic),
                            **({"reconciliation_required": True} if missing_launch else {}), **deadline_field}
            if state.guarded_exists(launch, policies):
                return {"status": "uncertain", "stage": "bootstrap", "bootstrap_dir": str(directory),
                        "reason": "Bootstrap worker has no confirmed terminal evidence", "phase_id": identifier,
                        "unresolved_operations": [{"operation": identifier, "error": "Worker outcome is unconfirmed"}],
                        **deadline_field}
            if deadline_time is not None and datetime.now(timezone.utc) >= deadline_time:
                return {"status": "blocked", "bootstrap_dir": str(directory),
                        "reason": "Autonomous bootstrap deadline reached", **deadline_field}
            return {"status": "interrupted", "stage": "bootstrap", "bootstrap_dir": str(directory), **deadline_field}
        if observed["status"] == "running":
            return running_or_reconcile(identifier, number)
        intent = observed.get("intent")
        argv = intent.get("argv") if isinstance(intent, dict) else None
        if (not isinstance(argv, list) or len(argv) != 5 or not isinstance(argv[0], str)
                or not Path(argv[0]).is_absolute() or argv[1:] != ["-I", "-B", str(Path(__file__).resolve()), "--worker"]):
            return reconcile_invalid_binding()
        try:
            journal.require_same_request(intent, argv, project, payload, locks, None, deadline)
        except ValueError:
            return reconcile_invalid_binding()
        if observed["status"] == "uncertain":
            if observed.get("process", {}).get("status") == "exited":
                try:
                    if later_attempt_exists(directory, number, policies):
                        earlier_exited = observed
                        continue
                except (OSError, ValueError, TypeError) as error:
                    return reconcile_invalid_binding({"operation": identifier, "error": str(error)}, binding_invalid=False)
                try:
                    result = recovered_result(directory, identifier, observed, config, policies, **target_args)
                except (OSError, ValueError, TypeError) as error:
                    return {"status": "uncertain", "stage": "bootstrap", "bootstrap_dir": str(directory),
                            "phase_id": identifier, "reason": "Bootstrap output requires reconciliation: " + str(error),
                            "reconciliation_required": True, "observation": observed, **deadline_field}
                if result is None:
                    return {"status": "uncertain", "stage": "bootstrap", "bootstrap_dir": str(directory),
                            "reason": "Exited bootstrap has no complete response; controller may have started",
                            "reconciliation_required": True, "observation": observed, **deadline_field}
                if result.get("contract_path") is None:
                    return {"status": "blocked", "stage": "bootstrap", "bootstrap_dir": str(directory),
                            "reason": "Bootstrap exit status is unavailable", "observation": observed,
                            "recovered_response": result, **deadline_field}
                result = controller_result(project, config["workflow"], result, policies, **controller_args)
                return {**result, "bootstrap_dir": str(directory)}
            try:
                if later_attempt_exists(directory, number, policies):
                    return reconcile_invalid_binding(binding_invalid=False)
            except (OSError, ValueError, TypeError):
                return reconcile_invalid_binding()
            return {"status": "uncertain", "stage": "bootstrap", "bootstrap_dir": str(directory),
                    "observation": observed, **deadline_field}
        if observed["result"].get("exit_code") != 0:
            return reconcile_invalid_binding(binding_invalid=False)
        try:
            if later_attempt_exists(directory, number, policies):
                return reconcile_invalid_binding(binding_invalid=False)
        except (OSError, ValueError, TypeError):
            return reconcile_invalid_binding()
        try:
            with journal.open_regular(directory / (identifier + "-stdout")) as handle:
                raw = handle.read()
            if hashlib.sha256(raw).hexdigest() != observed["result"].get("stdout_sha256"):
                raise ValueError("Bootstrap result changed after observation")
            result = decode_result(raw, config, policies, **target_args)
        except (OSError, ValueError, TypeError) as error:
            return {"status": "uncertain", "stage": "bootstrap", "bootstrap_dir": str(directory),
                    "phase_id": identifier, "reason": "Bootstrap output requires reconciliation: " + str(error),
                    "reconciliation_required": True, "observation": observed, **deadline_field}
        if not isinstance(result, dict) or not isinstance(result.get("status"), str):
            raise ValueError("Invalid bootstrap result")
        if result.get("contract_path") is not None:
            result = controller_result(project, config["workflow"], result, policies, **controller_args)
        return {**result, "bootstrap_dir": str(directory), **(deadline_field if not result.get("contract_path") else {})}
    if earlier_exited is not None:
        return reconcile_invalid_binding(binding_invalid=False)
    return {"status": "blocked", "bootstrap_dir": str(directory), "reason": "Bootstrap technical retry limit reached", **deadline_field}


def bootstrap_directory(project, context, policies):
    """Find the original bootstrap by request identity, including earlier digest layouts."""
    group = project / "plans" / ".bootstrap-operations"
    state.guard_excluded_paths(group, policies, scope=True, pinned=bool(policies))
    repository_key = sorted((item["id"], item["path"]) for item in context["repositories"])

    def normalized(path):
        value = Path(path)
        if not value.is_absolute() or ".." in value.parts:
            raise ValueError("Invalid existing bootstrap repository path")
        value = state.guard_excluded_paths(value, policies, pinned=bool(policies))
        return str(value if policies else value.resolve())

    def normalized_plan(path):
        if path is None:
            return None
        if not isinstance(path, str) or not Path(path).is_absolute() or ".." in Path(path).parts:
            raise ValueError("Invalid existing bootstrap plan path")
        value = state.guard_excluded_paths(Path(path), policies, pinned=bool(policies))
        return str(value if policies else value.parent.resolve() / value.name)
    identity = state.digest({"project": str(project), "workflow": context["workflow"],
                             "request": context["original_request"], "plan_path": context["source_path"],
                             "repositories": repository_key})
    target = group / identity
    matches = []
    with state.open_directory(group, create=True) as parent:
        for name in sorted(os.listdir(parent)):
            if not re.fullmatch(r"[0-9a-f]{64}", name):
                continue
            directory = group / name
            state.guard_excluded_paths(directory, policies, scope=True, pinned=bool(policies))
            config_path = directory / "bootstrap-config.json"
            if not state.guarded_exists(config_path, policies):
                continue
            config, _ = journal.read(config_path)
            if not isinstance(config, dict):
                raise ValueError("Invalid existing bootstrap configuration")
            repo = config.get("repositories")
            if not isinstance(repo, list) or not all(isinstance(item, dict) and set(item) == {"id", "path"}
                                                     and isinstance(item["id"], str) and isinstance(item["path"], str)
                                                     for item in repo):
                raise ValueError("Invalid existing bootstrap repository mapping")
            if (config.get("project") == str(project) and config.get("workflow") == context["workflow"]
                    and config.get("request") == context["original_request"]
                    and normalized_plan(config.get("plan_path")) == context["source_path"]
                    and sorted((item["id"], normalized(item["path"])) for item in repo) == repository_key):
                matches.append(directory)
    if len(matches) > 1:
        raise ValueError("Multiple existing bootstraps require reconciliation")
    return matches[0] if matches else target


def advance(project_root, workflow, run_dir, request, authorization, approved_at, repositories, read_policy,
            host, executable, *, plan_path=None):
    """Start or observe the single bootstrap for these caller-owned inputs."""
    project, run = Path(project_root), Path(run_dir)
    if (not project.is_absolute() or not run.is_absolute() or ".." in project.parts or ".." in run.parts
            or workflow not in {"ship", "fix"} or run.parent != project / "plans" / ("." + workflow + "-runs")):
        raise ValueError("Invalid autonomous bootstrap run directory")
    state.relative_path(run.name)
    if (not isinstance(request, str) or not request.strip() or not isinstance(authorization, str)
            or not authorization.strip() or not isinstance(approved_at, str)):
        raise ValueError("Explicit autonomy authorization and original request are required")
    approved = datetime.fromisoformat(approved_at.replace("Z", "+00:00"))
    if approved.tzinfo is None or approved.utcoffset() is None or approved > datetime.now(timezone.utc):
        raise ValueError("Autonomy authorization time must be known and not in the future")
    if (host not in {"codex", "claude"} or not isinstance(executable, str)
            or not Path(executable).is_absolute() or ".." in Path(executable).parts):
        raise ValueError("An identified host and absolute executable are required")
    try:
        context = planner.context_module.build(project, workflow, request, repositories, read_policy, plan_path=plan_path)
    except FileNotFoundError:
        if workflow != "ship" or not isinstance(plan_path, str):
            raise
        policy_input = {"repo_paths": {item["id"]: item["path"] for item in repositories},
                        "read_excludes": read_policy["read_excludes"]}
        if read_policy["inherited_read_policy"] is not None:
            policy_input["inherited_read_policy"] = read_policy["inherited_read_policy"]
        policies = state.read_policy_input(policy_input)
        source = state.guard_excluded_paths(Path(plan_path), policies, pinned=bool(policies))
        if not policies:
            source = source.parent.resolve() / source.name
        resolved_repos = []
        for item in repositories:
            path = state.guard_excluded_paths(Path(item["path"]), policies, pinned=bool(policies))
            resolved_repos.append({"id": item["id"], "path": str(path if policies else path.resolve())})
        identity = {"workflow": "ship", "original_request": request, "source_path": str(source),
                    "repositories": resolved_repos}
        original_dir = bootstrap_directory(project, identity, policies)
        config_path = state.guard_excluded_paths(original_dir / "bootstrap-config.json", policies, pinned=bool(policies))
        if not state.guarded_exists(config_path, policies):
            raise ValueError("Missing plan has no matching archived bootstrap")
        existing, _ = journal.read(config_path)
        prior_run = Path(existing.get("run_dir", "")) if isinstance(existing, dict) else Path()
        if (not prior_run.is_absolute() or prior_run.parent != project / "plans/.ship-runs"
                or ".." in prior_run.parts):
            raise ValueError("Archived bootstrap has an invalid run directory")
        state.relative_path(prior_run.name)
        contract = state.guard_excluded_paths(prior_run / "contract.json", policies, pinned=bool(policies))
        archived = planner.context_module.prepare.existing.workflow.contract(str(contract), inherited_policy=policies)
        if (archived.get("_archive", {}).get("status") not in {"archived", "recovery-required"}
                or archived.get("plan_path") != str(source)):
            raise ValueError("Missing plan does not match the verified archived run")
        snapshot = state.guard_excluded_paths(Path(archived["approved_snapshot"]), policies, pinned=bool(policies))
        data = state.capture_bytes(snapshot)
        if hashlib.sha256(data).hexdigest() != archived.get("plan_sha256"):
            raise ValueError("Archived approved plan snapshot changed")
        context = planner.context_module.build(project, workflow, request, repositories, read_policy,
                                               plan_path=plan_path, archived_source=data)
    roots = {item["id"]: item["path"] for item in context["repositories"]}
    policy_input = {"repo_paths": roots, "read_excludes": read_policy["read_excludes"]}
    if read_policy["inherited_read_policy"] is not None:
        policy_input["inherited_read_policy"] = read_policy["inherited_read_policy"]
    policies = state.read_policy_input(policy_input)
    state.guard_excluded_paths(run, policies, pinned=bool(policies))
    state.guard_excluded_paths(Path(__file__).resolve(), policies, pinned=bool(policies))
    state.guard_excluded_paths(Path(sys.executable), policies, pinned=bool(policies))
    state.guard_excluded_paths(Path("/tmp"), policies, pinned=bool(policies))
    directory = bootstrap_directory(project, context, policies)
    state.guard_excluded_paths(directory, policies, scope=True, pinned=bool(policies))
    with state.open_directory(directory, create=True):
        pass
    started = datetime.now(timezone.utc)
    config = {"schema_version": 1, "project": str(project), "workflow": workflow, "run_dir": str(run),
              "request": request, "authorization": authorization, "approved_at": approved_at,
              "repositories": repositories, "read_policy": read_policy, "plan_path": plan_path,
              "context_sha256": state.digest(context), "host": host, "executable": executable,
              "target_receipt_protocol": 1,
              "bootstrap_started_at": started.isoformat(), "bootstrap_deadline_at": (started + timedelta(days=1)).isoformat()}
    config_path = directory / "bootstrap-config.json"
    try:
        journal.publish(config_path, config)
    except FileExistsError:
        existing, _ = journal.read(config_path)
        if (not isinstance(existing, dict) or existing.get("schema_version") != 1
                or existing.get("project") != str(project) or existing.get("context_sha256") != state.digest(context)
                or existing.get("workflow") != workflow or existing.get("request") != request
                or existing.get("read_policy") != read_policy or existing.get("host") not in {"codex", "claude"}
                or not isinstance(existing.get("executable"), str) or not Path(existing["executable"]).is_absolute()
                or not isinstance(existing.get("run_dir"), str)
                or Path(existing["run_dir"]).parent != project / "plans" / ("." + workflow + "-runs")
                or not isinstance(existing.get("authorization"), str) or not existing["authorization"].strip()
                or not isinstance(existing.get("approved_at"), str)):
            raise ValueError("Existing bootstrap differs from the original input")
        prior = datetime.fromisoformat(existing["approved_at"].replace("Z", "+00:00"))
        if prior.tzinfo is None or prior.utcoffset() is None or prior > datetime.now(timezone.utc):
            raise ValueError("Existing bootstrap authorization time is invalid")
        config = existing
    started_text, deadline = config.get("bootstrap_started_at"), config.get("bootstrap_deadline_at")
    protocol = config.get("target_receipt_protocol")
    if protocol is not None and (type(protocol) is not int or protocol != 1):
        return status(project, directory, config["repositories"], config["read_policy"])
    if started_text is not None or deadline is not None:
        try:
            start_time, end_time = journal.parse_deadline(started_text), journal.parse_deadline(deadline)
            if (start_time is None or end_time is None or start_time > datetime.now(timezone.utc)
                    or end_time != start_time + timedelta(days=1)):
                raise ValueError("Invalid bootstrap deadline binding")
        except (ValueError, TypeError, AttributeError, OverflowError):
            return status(project, directory, config["repositories"], config["read_policy"])
    else:
        existing_status = status(project, directory, config["repositories"], config["read_policy"])
        if existing_status.get("deadline_audit_error"):
            return existing_status
    payload = json.dumps(config, sort_keys=True, ensure_ascii=True)
    argv = [sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--worker"]
    locks = journal.repository_locks.paths([str(project)], write=False)
    for lock in locks:
        state.guard_excluded_paths(Path(lock["path"]), policies, pinned=bool(policies))
    earlier_exited = None
    for attempt in range(1, 5):
        identifier = "bootstrap-" + str(attempt)
        marker, diagnostic, launch, _ = preintent_retry.paths(directory, identifier)
        state.guard_excluded_paths(marker, policies, pinned=bool(policies))
        state.guard_excluded_paths(diagnostic, policies, pinned=bool(policies))
        state.guard_excluded_paths(launch, policies, pinned=bool(policies))
        if state.guarded_exists(marker, policies):
            try:
                preintent_retry.validate(directory, identifier, None, project, payload, locks, deadline,
                                          policies=policies, state=state, journal=journal)
            except BlockingIOError:
                return status(project, directory, config["repositories"], config["read_policy"])
            except (OSError, ValueError, TypeError):
                return status(project, directory, config["repositories"], config["read_policy"])
            continue
        try:
            observed = journal.inspect(directory, identifier)
        except (OSError, ValueError, TypeError):
            return status(project, directory, config["repositories"], config["read_policy"])
        if earlier_exited is not None and observed.get("status") != "absent":
            return status(project, directory, config["repositories"], config["read_policy"])
        if observed["status"] == "running":
            _, _, launch, _ = preintent_retry.paths(directory, identifier)
            state.guard_excluded_paths(launch, policies, pinned=bool(policies))
            if state.guarded_exists(launch, policies):
                try:
                    preintent_retry.validate_launch(directory, identifier, None, project, payload, locks, deadline,
                                                    policies=policies, state=state, journal=journal)
                except (OSError, ValueError, TypeError):
                    return status(project, directory, config["repositories"], config["read_policy"])
        elif observed["status"] in {"uncertain", "finished"}:
            try:
                recorded_argv = observed["intent"].get("argv")
                if (not isinstance(recorded_argv, list) or len(recorded_argv) != 5
                        or not isinstance(recorded_argv[0], str) or not Path(recorded_argv[0]).is_absolute()
                        or recorded_argv[1:] != ["-I", "-B", str(Path(__file__).resolve()), "--worker"]):
                    raise ValueError("Invalid bootstrap operation command")
                journal.require_same_request(observed["intent"], recorded_argv, project, payload, locks, None, deadline)
            except (ValueError, KeyError, TypeError):
                return status(project, directory, config["repositories"], config["read_policy"])
        if observed["status"] == "absent":
            try:
                later = operation_remnants(directory, identifier, policies) or later_attempt_exists(directory, attempt, policies)
            except (OSError, ValueError, TypeError):
                return status(project, directory, config["repositories"], config["read_policy"])
            if later:
                return status(project, directory, config["repositories"], config["read_policy"])
            if earlier_exited is not None:
                return status(project, directory, config["repositories"], config["read_policy"])
            if deadline is not None and datetime.now(timezone.utc) >= end_time:
                if state.guarded_exists(launch, policies) or state.guarded_exists(diagnostic, policies):
                    return status(project, directory, config["repositories"], config["read_policy"])
                return {"status": "blocked", "bootstrap_dir": str(directory), "reason": "Autonomous bootstrap deadline reached",
                        "bootstrap_deadline_at": deadline}
            if state.guarded_exists(diagnostic, policies):
                with journal.open_regular(diagnostic) as handle:
                    error = handle.read().decode("utf-8", errors="replace")
                if error:
                    try:
                        retired = preintent_retry.record(directory, identifier, None, project, payload, locks, deadline,
                                                        policies=policies, state=state, journal=journal)
                    except (OSError, ValueError, TypeError):
                        return status(project, directory, config["repositories"], config["read_policy"])
                    if retired:
                        continue
                    return status(project, directory, config["repositories"], config["read_policy"])
            if state.guarded_exists(launch, policies):
                return status(project, directory, config["repositories"], config["read_policy"])
            try:
                worker = journal.start_worker(directory, identifier, argv, str(project), payload, locks=locks, deadline=deadline)
            except ValueError:
                if state.guarded_exists(marker, policies):
                    return status(project, directory, config["repositories"], config["read_policy"])
                raise
            if worker is not None:
                threading.Thread(target=worker.wait, daemon=True).start()
            observed = journal.inspect(directory, identifier)
        if observed["status"] in {"absent", "running"}:
            try:
                later = later_attempt_exists(directory, attempt, policies)
            except (OSError, ValueError, TypeError):
                return status(project, directory, config["repositories"], config["read_policy"])
            if later:
                return status(project, directory, config["repositories"], config["read_policy"])
            return {"status": "running", "stage": "bootstrap", "bootstrap_dir": str(directory)}
        if observed["status"] == "uncertain":
            if observed.get("process", {}).get("status") == "exited":
                try:
                    if later_attempt_exists(directory, attempt, policies):
                        earlier_exited = observed
                        continue
                except (OSError, ValueError, TypeError):
                    return status(project, directory, config["repositories"], config["read_policy"])
                try:
                    result = recovered_result(directory, identifier, observed, config, policies)
                except (OSError, ValueError, TypeError):
                    return status(project, directory, config["repositories"], config["read_policy"])
                if result is None:
                    return {"status": "uncertain", "stage": "bootstrap", "bootstrap_dir": str(directory),
                            "reason": "Exited bootstrap has no complete response; controller may have started",
                            "reconciliation_required": True, "observation": observed}
                if result.get("contract_path") is None:
                    return {"status": "blocked", "stage": "bootstrap", "bootstrap_dir": str(directory),
                            "reason": "Bootstrap exit status is unavailable", "observation": observed,
                            "recovered_response": result}
                result = controller_result(project, workflow, result, policies)
                return {**result, "bootstrap_dir": str(directory)}
            if later_attempt_exists(directory, attempt, policies):
                return status(project, directory, config["repositories"], config["read_policy"])
            return {"status": "uncertain", "bootstrap_dir": str(directory), "observation": observed}
        if observed["result"].get("exit_code") != 0:
            return status(project, directory, config["repositories"], config["read_policy"])
        if later_attempt_exists(directory, attempt, policies):
            return status(project, directory, config["repositories"], config["read_policy"])
        try:
            with journal.open_regular(directory / (identifier + "-stdout")) as handle:
                raw = handle.read()
            if hashlib.sha256(raw).hexdigest() != observed["result"].get("stdout_sha256"):
                raise ValueError("Bootstrap result changed after observation")
            result = decode_result(raw, config, policies)
        except (OSError, ValueError, TypeError):
            return status(project, directory, config["repositories"], config["read_policy"])
        if not isinstance(result, dict) or not isinstance(result.get("status"), str):
            raise ValueError("Invalid bootstrap result")
        if result.get("contract_path") is not None:
            result = controller_result(project, workflow, result, policies)
        return {**result, "bootstrap_dir": str(directory),
                **({"bootstrap_deadline_at": deadline} if deadline is not None and not result.get("contract_path") else {})}
    if earlier_exited is not None:
        return status(project, directory, config["repositories"], config["read_policy"])
    return {"status": "blocked", "bootstrap_dir": str(directory), "reason": "Bootstrap technical retry limit reached"}


def retains_read_policy(required, declared):
    """Accept exclusions covered by an equal or broader declared protected path."""
    combined = (*required, *declared)
    def protected(policies):
        return [state.guard_excluded_paths(Path(root), combined, pinned=bool(combined)) / exclusion
                for root, exclusions in policies for exclusion in exclusions]
    accepted = protected(declared)
    return all(any(item == cover or item.is_relative_to(cover) for cover in accepted)
               for item in protected(required))


def worker(config):
    """Reconcile planning until the normal detached controller has started."""
    script = Path(__file__).resolve().parent.parent / "scripts" / "ship_run.py"
    runner = load("runner", script)
    argv = ["auto-step", "--workflow", config["workflow"], "--run-dir", config["run_dir"],
            "--request", config["request"], "--authorization", config["authorization"],
            "--approved-at", config["approved_at"], "--repositories", json.dumps(config["repositories"]),
            "--read-policy", json.dumps(config["read_policy"]), "--host", config["host"],
            "--executable", config["executable"]]
    if config["plan_path"] is not None:
        argv += ["--plan-path", config["plan_path"]]
    if config.get("bootstrap_deadline_at") is not None:
        argv += ["--proposal-deadline", config["bootstrap_deadline_at"]]
    revision = 0
    feedback = None
    technical_used = 0
    protocol = config.get("target_receipt_protocol")
    if protocol is not None and (type(protocol) is not int or protocol != 1):
        return {"status": "blocked", "stage": "bootstrap", "reason": "Unsupported bootstrap target receipt protocol"}
    selected = None

    def publish_target(prepared):
        nonlocal selected
        try:
            roots = {item["id"]: item["path"] for item in config["repositories"]}
            policy = {"repo_paths": roots, "read_excludes": config["read_policy"]["read_excludes"]}
            if config["read_policy"]["inherited_read_policy"] is not None:
                policy["inherited_read_policy"] = config["read_policy"]["inherited_read_policy"]
            policies = state.read_policy_input(policy)
            state.guard_excluded_paths(Path(__file__).with_name("bootstrap_receipt.py"), policies, pinned=bool(policies))
            receipt = load("bootstrap_receipt")
            contract = Path(prepared["contract_path"])
            state.guard_excluded_paths(contract, policies, pinned=bool(policies))
            with journal.open_regular(contract) as handle:
                contract_bytes = handle.read()
            digest = hashlib.sha256(contract_bytes).hexdigest()
            if digest != prepared.get("contract_sha256"):
                raise ValueError("Prepared contract changed before recording the target")
            contract_policies = state.read_policy_input(json.loads(contract_bytes))
            if not retains_read_policy(policies, contract_policies):
                raise ValueError("Selected contract does not retain the bootstrap read policy")
            record = {"schema_version": 1, "event": "bootstrap-target", "config_sha256": receipt.config_digest(config),
                      "contract_path": str(contract), "contract_sha256": digest,
                      "preparation_status": prepared["status"]}
            receipt.validate_receipt(record, config)
            if selected is not None:
                if selected != record:
                    raise ValueError("Bootstrap selected a different target after recording it")
                return (*policies, *contract_policies)
            if protocol == 1:
                data = json.dumps(record, sort_keys=True, ensure_ascii=True) + "\n"
                if sys.stdout.write(data) != len(data):
                    raise OSError("Incomplete bootstrap target receipt write")
                sys.stdout.flush()
            selected = record
            return (*policies, *contract_policies)
        except Exception as error:
            raise BootstrapReceiptError(str(error)) from error

    while True:
        try:
            deadline = journal.parse_deadline(config.get("bootstrap_deadline_at"))
            if deadline is not None and datetime.now(timezone.utc) >= deadline:
                return {"status": "blocked", "stage": "bootstrap", "reason": "Autonomous bootstrap deadline reached"}
            current = planner.context_module.build(config["project"], config["workflow"], config["request"],
                config["repositories"], config["read_policy"], plan_path=config["plan_path"])
            if state.digest(current) != config["context_sha256"]:
                raise ValueError("Approved bootstrap input changed after the original request")
            attempt = [*argv, "--proposal-revision", str(revision),
                       "--proposal-retry-limit", str(3 - technical_used)]
            if feedback is not None:
                attempt += ["--proposal-feedback", json.dumps(feedback, ensure_ascii=True, sort_keys=True)]
            result = runner.main(attempt, prepared_callback=publish_target)
            if result.get("stage") == "proposal" and result.get("status") == "revise":
                used = result.get("technical_retries_used")
                if type(used) is not int or used < 0 or used > 3 - technical_used:
                    raise ValueError("Invalid planner technical retry accounting")
                technical_used += used
                if revision >= 3:
                    return {"status": "blocked", "stage": "proposal", "reason": "Proposal revision limit reached",
                            "validation_path": result.get("validation_path"), "last_failure": result.get("reason")}
                feedback = {"reason": result["reason"], "previous_proposal": result["previous_proposal"]}
                revision += 1
                continue
            if result.get("stage") not in {"proposal", "slicer"} or result.get("status") not in {"running", "uncertain"}:
                return result
            time.sleep(.5)
        except BootstrapReceiptError as error:
            return {"status": "blocked", "stage": "bootstrap", "reason": str(error)}
        except Exception as error:
            try:
                recovery = load("bootstrap_recovery")
                result = recovery.record(config, revision, feedback, error, state=state, journal=journal,
                                         find_directory=bootstrap_directory)
            except Exception as recovery_error:
                return {"status": "blocked", "stage": "bootstrap", "reason": str(error),
                        "recovery_error": str(recovery_error)}
            if result["status"] == "blocked":
                return result
            time.sleep(.5)


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] != "--worker":
        raise SystemExit("Bootstrap worker is internal")
    print(json.dumps(worker(json.load(sys.stdin)), ensure_ascii=True, sort_keys=True))
