"""Durable records for external operations executed by the run supervisor.

An intent is published before starting a process. A process result is an observation,
not evidence that the operation achieved its semantic goal. An intent without a
result is deliberately reported as uncertain until the caller reconciles it.
"""

import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import select
import signal
import stat
import subprocess
import sys
import time
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone


_path_spec = importlib.util.spec_from_file_location("ship_operation_paths", Path(__file__).with_name("descriptor_paths.py"))
descriptor_paths = importlib.util.module_from_spec(_path_spec)
_path_spec.loader.exec_module(descriptor_paths)
_locks_spec = importlib.util.spec_from_file_location("ship_repository_locks", Path(__file__).with_name("repository_locks.py"))
repository_locks = importlib.util.module_from_spec(_locks_spec)
_locks_spec.loader.exec_module(repository_locks)
_process_spec = importlib.util.spec_from_file_location("ship_process_guard", Path(__file__).with_name("process_guard.py"))
process_guard = importlib.util.module_from_spec(_process_spec)
_process_spec.loader.exec_module(process_guard)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def policy_access(*, require_cached=False):
    """Use the already-loaded guard when an inherited policy is active."""
    key = "ship_controller_binding:" + str(Path(__file__).resolve().with_name("controller_binding.py"))
    binding_module = sys.modules.get(key)
    if binding_module is not None:
        try:
            state, guard = binding_module.runtime_access()
            return SimpleNamespace(state=state, guard=guard)
        except ValueError:
            if require_cached or binding_module.current() is not None:
                raise
    elif require_cached:
        raise ValueError("Original controller policy guard is unavailable")
    spec = importlib.util.spec_from_file_location("ship_operation_runtime_access", Path(__file__).with_name("runtime_access.py"))
    access = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(access)
    return access


def open_directory(path):
    return descriptor_paths.open_directory(path, require=require)


def open_regular(path):
    return descriptor_paths.capture_open(Path(path), open_directory=open_directory, require=require)


def now():
    return datetime.now(timezone.utc).isoformat()


def unresolved_attribution_status(record, *, include_running=False):
    """Retain an interrupted attribution across nested supervisor status wrappers."""
    for _ in range(64):
        if not isinstance(record, dict):
            return None
        if (record.get("stage") == "slice-check-attribution" and record.get("observation_only") is True
                and (record.get("reconciliation_required") is True
                     or (include_running and record.get("status") == "running"))):
            return record
        record = record.get("last_result")
    if isinstance(record, dict):
        return {"status": "uncertain", "stage": "slice-check-attribution", "observation_only": True,
                "reconciliation_required": True, "next_action": "observe",
                "reason": "Nested controller status requires reconciliation"}
    return None


def unresolved_attribution_operations(directory, operations, contract, config, *, runtime, inherited_policy=()):
    """Find attribution workers that cannot be confirmed finished under the selected policy."""
    pattern = re.compile(r"(auto-slice-check-attribution-[0-9a-f]{64}-[0-9a-f]{64})(?:\.lock|-[A-Za-z0-9_.-]+)")
    telemetry = Path(contract).parent / "telemetry"
    try:
        with runtime.state.controller_binding.scope(contract, inherited_policy, config["contract_sha256"]):
            runtime.guard(contract, [operations, telemetry], inherited_policy=inherited_policy,
                          expected_sha256=config["contract_sha256"])
            policies = runtime.state.contract_read_policy(contract)
            runtime.state.guard_excluded_paths(operations, policies, scope=True, pinned=bool(policies))
            runtime.state.guard_excluded_paths(telemetry, policies, scope=True, pinned=bool(policies))
            names = list(os.listdir(directory))
            try:
                with open_directory(telemetry) as telemetry_fd:
                    names.extend(os.listdir(telemetry_fd))
            except FileNotFoundError:
                pass
        identifiers = sorted({match.group(1) for name in names if (match := pattern.fullmatch(name))})
    except (OSError, ValueError, TypeError, KeyError) as error:
        return [{"operation": None, "observation": {"status": "unavailable", "possibly_live": True, "reason": str(error)}}]
    unresolved = []
    try:
        with runtime.state.controller_binding.scope(contract, inherited_policy, config["contract_sha256"]):
            for identifier in identifiers:
                try:
                    runtime.guard(contract, [operations / (identifier + "-task.json"),
                                             operations / (identifier + "-worker-request.json"),
                                             operations / (identifier + "-intent.json")], inherited_policy=inherited_policy,
                                  expected_sha256=config["contract_sha256"])
                    observation = inspect_current(operations, identifier)
                except (OSError, ValueError, TypeError, KeyError) as error:
                    observation = {"status": "unavailable", "reason": str(error)}
                if (not isinstance(observation, dict) or observation.get("status") != "finished"
                        or observation.get("binding_status") == "unverified"):
                    observation = ({**observation, "possibly_live": True} if isinstance(observation, dict)
                                   else {"status": "unavailable", "possibly_live": True})
                    unresolved.append({"operation": identifier, "observation": observation})
    except (OSError, ValueError, TypeError, KeyError) as error:
        unresolved.append({"operation": None, "observation": {"status": "unavailable", "possibly_live": True,
                                                               "reason": str(error)}})
    return unresolved


def publish(path, value, *, policy_contract=None, inherited_policy=(), expected_contract_sha256=None, before_link=None):
    """Publish complete JSON exactly once, including across interrupted writes."""
    binding_module = sys.modules.get("ship_controller_binding:" + str(Path(__file__).resolve().with_name("controller_binding.py")))
    active = binding_module.current() if binding_module is not None else None
    if policy_contract is None and active is not None:
        policy_contract = active["contract_path"]
    guard = None
    if policy_contract is not None:
        access = policy_access(require_cached=bool(inherited_policy) or expected_contract_sha256 is not None)
        access.guard(policy_contract, [path, path.parent], inherited_policy=inherited_policy,
                     expected_sha256=expected_contract_sha256)
        guard = lambda name: access.guard(policy_contract, [path.parent / name], inherited_policy=inherited_policy,
                                          expected_sha256=expected_contract_sha256)
    with open_directory(path.parent) as directory:
        publish_at(directory, path.name, value, guard=guard, before_link=before_link)


def publish_at(directory, name, value, *, guard=None, before_link=None):
    payload = (json.dumps(value, sort_keys=True, ensure_ascii=True) + "\n").encode()
    temporary = ".operation-" + secrets.token_hex(16) + ".tmp"
    if guard is not None:
        guard(temporary)
    created = False
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        created = True
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        if guard is not None:
            guard(name)
        if before_link is not None:
            before_link()
        os.link(temporary, name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
        os.fsync(directory)
    finally:
        if created:
            os.unlink(temporary, dir_fd=directory)


def read(path):
    with open_regular(path) as handle:
        content = handle.read()
    return json.loads(content), hashlib.sha256(content).hexdigest()


def file_sha256(path):
    hasher = hashlib.sha256()
    with open_regular(path) as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def open_at(directory, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    try:
        require(stat.S_ISREG(os.fstat(fd).st_mode), "Operation artifact is not a regular file")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def read_at(directory, name):
    with open_at(directory, name) as handle:
        content = handle.read()
    return json.loads(content), hashlib.sha256(content).hexdigest()


def sha256_at(directory, name):
    hasher = hashlib.sha256()
    with open_at(directory, name) as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def exists_at(directory, name):
    try:
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return False
    require(not stat.S_ISLNK(info.st_mode), "Operation artifact cannot be a symlink")
    return True


def validate_identifier(identifier):
    if not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", identifier):
        raise ValueError("Invalid operation ID")


def operation_paths(directory, identifier):
    validate_identifier(identifier)
    directory = Path(directory)
    if not directory.is_absolute() or ".." in directory.parts:
        raise ValueError("Operation directory must be an existing absolute directory")
    with open_directory(directory):
        pass
    return (directory / (identifier + "-intent.json"),
            directory / (identifier + "-result.json"),
            directory / (identifier + "-stdout"),
            directory / (identifier + "-stderr"))


def validate_request(directory, identifier, argv, cwd, stdin, locks):
    paths = operation_paths(directory, identifier)
    if not isinstance(argv, list) or not argv or not all(isinstance(item, str) and item for item in argv):
        raise ValueError("Operation argv must contain nonempty strings")
    cwd = Path(cwd)
    if not cwd.is_absolute() or not cwd.is_dir():
        raise ValueError("Operation cwd must be an existing absolute directory")
    if stdin is not None and not isinstance(stdin, str):
        raise ValueError("Operation stdin must be text")
    if not isinstance(locks, list):
        raise ValueError("Operation locks must be a list")
    if locks:
        lock_root = repository_locks.directory(create=True)
        names = []
        for item in locks:
            if not isinstance(item, dict) or set(item) != {"path", "mode"} or item["mode"] not in {"shared", "exclusive"}:
                raise ValueError("Invalid repository lock")
            path = Path(item["path"])
            if path.parent != lock_root or not re.fullmatch(r"[0-9a-f]{64}\.lock", path.name):
                raise ValueError("Invalid repository lock path")
            names.append(path.name)
        if len(set(names)) != len(names) or names != sorted(names):
            raise ValueError("Repository locks must be unique and sorted")
    return paths, cwd


def guard_operation(policy_contract, directory, identifier, cwd):
    if policy_contract is None:
        return
    validate_identifier(identifier)
    access = policy_access()
    root = Path(directory)
    suffixes = (".lock", "-intent.json", "-result.json", "-process.json", "-process-end.json", "-stdout", "-stderr",
                "-worker-stderr", "-worker-request.json", "-worker-binding.json", "-handoff-failure.json",
                "-handoff-complete.json")
    if identifier.startswith("auto-amendment-check-"):
        suffixes += ("-amendment-retry.json",)
    if identifier.startswith("auto-implement-"):
        suffixes += ("-author-retired.json",)
    if identifier.startswith("auto-slice-implement-"):
        suffixes += ("-slice-author-retired.json",)
    if identifier.startswith("auto-repair-"):
        suffixes += ("-repair-retired.json",)
    if identifier.startswith(("auto-gate-repair-", "auto-plan-gap-")):
        suffixes += ("-gate-author-retired.json",)
    if identifier.startswith("auto-slice-repair-"):
        suffixes += ("-slice-repair-retired.json",)
    if identifier.startswith("auto-slice-gate-fix-"):
        suffixes += ("-slice-gate-retired.json",)
    if identifier.startswith(("auto-slice-plan-gap-", "auto-slice-failed-check-")):
        suffixes += ("-slice-gap-retired.json",)
    if identifier.startswith("auto-slice-repo-repair-"):
        suffixes += ("-slice-repo-retired.json",)
    if identifier.startswith("auto-matrix-refresh-"):
        suffixes += ("-matrix-retry.json",)
    if identifier.startswith(("auto-preflight-", "auto-pre-review-", "auto-gates-", "auto-slice-pre-review-")):
        suffixes += ("-gate-retry.json",)
    if identifier.startswith(("auto-checker-", "auto-amendment-probe-", "auto-review-", "auto-slice-review-")):
        suffixes += ("-phase-retry.json",)
    if identifier.startswith(("auto-gates-", "auto-pre-review-", "auto-preflight-", "auto-slice-pre-review-")):
        suffixes += ("-gate-task.json",)
    if identifier.startswith("auto-scenario-"):
        suffixes += ("-scenario-task.json", "-scenario-retired.json")
    access.guard(policy_contract, [root, Path(cwd), *(root / (identifier + suffix) for suffix in suffixes)])


def _inspect_at(directory, identifier, *, guard=None):
    intent, result = identifier + "-intent.json", identifier + "-result.json"
    stdout, stderr = identifier + "-stdout", identifier + "-stderr"
    if guard is not None:
        guard(intent)
    if not exists_at(directory, intent):
        return {"status": "absent"}
    request, intent_sha256 = read_at(directory, intent)
    if not isinstance(request, dict):
        raise ValueError("Invalid operation intent")
    if guard is not None:
        guard(result)
    if not exists_at(directory, result):
        uncertain = {"status": "uncertain", "intent": request, "intent_sha256": intent_sha256}
        process_name, end_name = identifier + "-process.json", identifier + "-process-end.json"
        if guard is not None:
            guard(process_name)
            guard(end_name)
        if exists_at(directory, process_name):
            process, process_hash = read_at(directory, process_name)
            require(isinstance(process, dict) and process.get("schema_version") == 1 and process.get("id") == identifier
                    and process.get("intent_sha256") == intent_sha256 and type(process.get("group")) is int
                    and process["group"] > 0,
                    "Invalid operation process binding")
            uncertain["process"] = {"group": process["group"], "status": "unconfirmed"}
            if exists_at(directory, end_name):
                end, _ = read_at(directory, end_name)
                require(isinstance(end, dict) and end.get("schema_version") == 1 and end.get("id") == identifier
                        and end.get("group") == process["group"] and end.get("start_sha256") == process_hash,
                        "Invalid operation process end binding")
                uncertain["process"]["status"] = "exited"
                uncertain["process"]["stdout_sha256"] = end.get("stdout_sha256")
                uncertain["process"]["stderr_sha256"] = end.get("stderr_sha256")
                if "deadline_expired" in end or "forced_kill" in end:
                    require(end.get("deadline_expired") is True and type(end.get("forced_kill")) is bool,
                            "Invalid operation deadline termination")
                    uncertain["process"]["deadline_expired"] = True
                    uncertain["process"]["forced_kill"] = end["forced_kill"]
        else:
            require(not exists_at(directory, end_name), "Operation process end has no start")
        return uncertain
    observation, _ = read_at(directory, result)
    if (not isinstance(observation, dict) or observation.get("schema_version") != 1
            or observation.get("id") != identifier or observation.get("intent_sha256") != intent_sha256):
        raise ValueError("Operation result does not bind its intent")
    for path, key in ((stdout, "stdout_sha256"), (stderr, "stderr_sha256")):
        if guard is not None:
            guard(path)
        if sha256_at(directory, path) != observation.get(key):
            raise ValueError("Operation output changed after publication")
    return {"status": "finished", "intent": request, "result": observation}


def inspect(directory, identifier, *, guard=None):
    """Report a running worker separately from an interrupted observation."""
    operation_paths(directory, identifier)
    with open_directory(directory) as parent:
        if guard is not None:
            guard(identifier + ".lock")
        try:
            fd = os.open(identifier + ".lock", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent)
        except FileNotFoundError:
            return _inspect_at(parent, identifier, guard=guard)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return {"status": "running"}
            try:
                return _inspect_at(parent, identifier, guard=guard)
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def confirmed_pre_dispatch_failure(parent, identifier, observed):
    """Recognize only a journaled worker preflight failure before any process was started."""
    result = observed.get("result") if observed.get("status") == "finished" else None
    error = result.get("error") if isinstance(result, dict) else None
    empty = hashlib.sha256(b"").hexdigest()
    return (isinstance(result, dict) and result.get("exit_code") is None
            and isinstance(error, str) and error.startswith("Agent preflight failed: ")
            and result.get("stdout_sha256") == result.get("stderr_sha256") == empty
            and not any(exists_at(parent, identifier + suffix) for suffix in
                        ("-process.json", "-process-end.json", "-handoff-complete.json", "-handoff-failure.json")))


def inspect_current(directory, identifier):
    """Observe a current worker without treating an unbound result as a new bound result."""
    module = sys.modules.get("ship_controller_binding:" + str(Path(__file__).resolve().with_name("controller_binding.py")))
    binding = module.current() if module is not None else None
    if binding is not None:
        access = policy_access(require_cached=True)
        root = Path(directory)
        access.guard(binding["contract_path"], [root, *(root / (identifier + suffix) for suffix in
            (".lock", "-intent.json", "-result.json", "-process.json", "-process-end.json", "-stdout", "-stderr",
             "-worker-request.json", "-worker-binding.json", "-handoff-failure.json", "-handoff-complete.json"))])
    observed = inspect(directory, identifier)
    if observed["status"] == "absent":
        if binding is None:
            if identifier.startswith("auto-preflight-"):
                return {"status": "uncertain", "binding_status": "unverified",
                        "binding_reason": "Preflight dispatch requires its original controller binding or legacy verification",
                        "observation": observed}
            return observed
        with open_directory(directory) as parent:
            if not exists_at(parent, identifier + "-worker-request.json"):
                return observed
            launch, _ = read_at(parent, identifier + "-worker-request.json")
            if not isinstance(launch, dict) or "worker_lock_sha256" not in launch:
                return observed
    if binding is None:
        intent = observed.get("intent")
        if (observed["status"] != "running" and isinstance(intent, dict)
                and ("worker_binding_sha256" in intent or intent.get("binding_handoff_required") is True)):
            return {"status": "uncertain", "binding_status": "unverified",
                    "binding_reason": "The original controller binding is required to reconcile this operation",
                    "observation": observed}
        return observed
    try:
        with open_directory(directory) as parent:
            launch = (read_at(parent, identifier + "-worker-request.json")[0]
                      if exists_at(parent, identifier + "-worker-request.json") else None)
            if isinstance(launch, dict) and "worker_lock_sha256" in launch:
                observed = inspect_bound_worker_lock(parent, directory, identifier, launch["worker_lock_sha256"], binding)
            failure_name = identifier + "-handoff-failure.json"
            if observed["status"] != "running" and exists_at(parent, failure_name):
                access.guard(binding["contract_path"], [Path(directory) / failure_name])
                failure, _ = read_at(parent, failure_name)
                _, intent_sha256 = read_at(parent, identifier + "-intent.json")
                require(isinstance(failure, dict) and set(failure) == {"schema_version", "id", "intent_sha256", "reason"}
                        and failure.get("schema_version") == 1 and failure.get("id") == identifier
                        and failure.get("intent_sha256") == intent_sha256
                        and isinstance(failure.get("reason"), str), "Invalid worker handoff failure")
                raise ValueError("Check runner handoff failed; operation requires reconciliation: " + failure["reason"])
            if observed["status"] != "running" and observed.get("intent", {}).get("binding_handoff_required") is True:
                complete_name = identifier + "-handoff-complete.json"
                if exists_at(parent, complete_name):
                    complete, _ = read_at(parent, complete_name)
                    _, intent_sha256 = read_at(parent, identifier + "-intent.json")
                    payload_hash = worker_binding_record(identifier, binding)["binding_sha256"]
                    require(complete == {"schema_version": 1, "id": identifier, "intent_sha256": intent_sha256,
                                         "binding_sha256": payload_hash}, "Check runner handoff confirmation differs")
                else:
                    require(confirmed_pre_dispatch_failure(parent, identifier, observed),
                            "Check runner handoff was not confirmed")
            verified = verify_worker_binding(parent, identifier, binding)
            if not verified:
                raise ValueError("Existing worker has no verifiable controller binding")
            _, digest = read_at(parent, identifier + "-worker-binding.json")
            require(isinstance(launch, dict) and launch.get("worker_binding_sha256") == digest,
                    "Worker request does not bind its controller policy")
            if observed.get("binding_status") == "unverified":
                return observed
            if observed["status"] == "absent":
                return observed
            if observed["status"] != "running":
                intent = observed.get("intent")
                require(isinstance(intent, dict) and intent.get("worker_binding_sha256") == digest,
                        "Operation intent does not bind its controller policy")
    except (ValueError, OSError) as error:
        if observed["status"] == "running":
            return {**observed, "binding_status": "unverified", "binding_reason": str(error)}
        return {"status": "uncertain", "binding_status": "unverified",
                "binding_reason": "Operation result requires controller binding reconciliation: " + str(error),
                "observation": observed}
    return observed


def execute(directory, identifier, argv, cwd, stdin=None, locks=None, policy_contract=None, *, inherited_lock=None,
            deadline=None, worker_lock_sha256=None):
    """Execute one operation once; duplicate calls return its recorded outcome.

    If the process disappears between intent and result, return uncertainty and
    leave the decision to the caller. A retry must use a new operation ID after
    the caller has reconciled the original process and its effects.
    """
    locks = [] if locks is None else locks
    validate_deadline(deadline, locks)
    validate_identifier(identifier)
    guard_operation(policy_contract, directory, identifier, cwd)
    _, cwd = validate_request(directory, identifier, argv, cwd, stdin, locks)
    with open_directory(directory) as parent:
        if inherited_lock is None:
            try:
                fd = os.open(identifier + ".lock", os.O_RDWR | os.O_NOFOLLOW, dir_fd=parent)
            except FileNotFoundError as error:
                name = identifier + "-worker-request.json"
                if identifier.startswith("auto-preflight-") and exists_at(parent, name):
                    launch, _ = read_at(parent, name)
                    if isinstance(launch, dict) and "worker_lock_sha256" in launch:
                        raise ValueError("Worker lock requires reconciliation") from error
                fd = descriptor_paths.open_shared_file(identifier + ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                                                       0o600, dir_fd=parent)
        else:
            require(type(inherited_lock) is int and inherited_lock >= 3, "Invalid inherited operation lock")
            fd = inherited_lock
            named = os.stat(identifier + ".lock", dir_fd=parent, follow_symlinks=False)
            require(stat.S_ISREG(named.st_mode) and os.path.samestat(named, os.fstat(fd)),
                    "Inherited operation lock was replaced")
        try:
            return _execute_with_lock(parent, fd, identifier, argv, cwd, stdin, locks, policy_contract, deadline,
                                      directory=directory, worker_lock_sha256=worker_lock_sha256)
        finally:
            os.close(fd)


def _execute_with_lock(parent, fd, identifier, argv, cwd, stdin, locks, policy_contract, deadline, *, directory=None,
                       worker_lock_sha256=None):
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        existing = _inspect_at(parent, identifier)
        if existing["status"] != "absent":
            require_same_request(existing["intent"], argv, cwd, stdin, locks, policy_contract, deadline)
            intent_lock = existing["intent"].get("worker_lock_sha256")
            name = identifier + "-worker-request.json"
            launch = (read_at(parent, name)[0] if identifier.startswith("auto-preflight-") and exists_at(parent, name)
                      else None)
            if ("worker_lock_sha256" in existing["intent"] or worker_lock_sha256 is not None
                    or isinstance(launch, dict) and "worker_lock_sha256" in launch):
                module = sys.modules.get("ship_controller_binding:" + str(Path(__file__).resolve().with_name("controller_binding.py")))
                binding = module.current() if module is not None else None
                require(intent_lock is not None and (worker_lock_sha256 is None or worker_lock_sha256 == intent_lock),
                        "Operation intent does not bind its worker lock")
                require(verify_worker_binding(parent, identifier, binding), "Worker controller binding is missing")
                if launch is None:
                    launch, _ = read_at(parent, name)
                _, binding_hash = read_at(parent, identifier + "-worker-binding.json")
                require(isinstance(launch, dict) and launch.get("worker_lock_sha256") == intent_lock
                        and launch.get("worker_binding_sha256") == binding_hash,
                        "Worker request does not bind its lock and controller")
                verify_worker_lock(parent, directory, identifier, fd, intent_lock, binding)
            return existing
        require_not_retired(parent, identifier)
        lock_fds = acquire_repository_locks(locks, deadline=deadline)
        try:
            return _execute_locked(parent, identifier, argv, cwd, stdin, locks, lock_fds, policy_contract, deadline,
                                   operation_fd=fd, directory=directory, worker_lock_sha256=worker_lock_sha256)
        finally:
            for lock_fd in reversed(lock_fds):
                os.close(lock_fd)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)


def require_same_request(request, argv, cwd, stdin, locks, policy_contract, deadline=None):
    stdin_hash = hashlib.sha256(stdin.encode()).hexdigest() if stdin is not None else None
    if (not isinstance(request, dict) or request.get("argv") != argv or request.get("cwd") != str(cwd)
            or request.get("stdin_sha256") != stdin_hash or request.get("locks", []) != locks
            or request.get("policy_contract") != policy_contract or request.get("deadline") != deadline):
        raise ValueError("Operation ID already belongs to a different request")


def worker_binding_record(identifier, binding):
    payload = json.dumps(binding, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode()
    return {"schema_version": 1, "id": identifier, "contract_path": binding["contract_path"],
            "contract_sha256": binding["contract_sha256"], "binding_sha256": hashlib.sha256(payload).hexdigest()}


def worker_binding_record_hash(record):
    payload = (json.dumps(record, sort_keys=True, ensure_ascii=True) + "\n").encode()
    return hashlib.sha256(payload).hexdigest()


def worker_lock_access(binding, directory, identifier):
    """Guard the lock-identity implementation and its artifacts before loading either."""
    binding_module = sys.modules.get("ship_controller_binding:" + str(Path(__file__).resolve().with_name("controller_binding.py")))
    require(binding_module is not None, "Original controller policy guard is unavailable")
    _, guard_paths = binding_module.runtime_access()
    module_path = Path(__file__).with_name("worker_lock_identity.py")
    root = Path(directory)
    options = {"inherited_policy": binding["inherited_policy"], "expected_sha256": binding["contract_sha256"]}
    guard_paths(binding["contract_path"], [module_path, root, root / (identifier + ".lock"),
                root / (identifier + "-worker-lock"), root / (identifier + "-worker-lock.json")], **options)
    spec = importlib.util.spec_from_file_location("ship_worker_lock_identity", module_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, lambda name: guard_paths(binding["contract_path"], [root / name], **options)


def guard_bound_worker_imports(access, binding):
    """Refuse a worker when its import trees contain an excluded path."""
    policies = access.state.contract_read_policy(binding["contract_path"])
    if policies:
        root = Path(__file__).resolve().parent
        for path in (root, root.parent / "scripts"):
            access.state.guard_excluded_paths(path, policies, scope=True, pinned=True)
    access.guard(binding["contract_path"], [Path(sys.executable)])


def verify_worker_lock(parent, directory, identifier, descriptor, digest, binding):
    require(binding is not None, "Worker lock requires the original controller binding")
    module, guard = worker_lock_access(binding, directory, identifier)
    return module.verify(parent, identifier, descriptor, digest, binding["contract_sha256"],
                         journal=worker_lock_journal(), guard=guard)


def inspect_bound_worker_lock(parent, directory, identifier, digest, binding):
    """Observe the operation while retaining the lock referenced by its launch."""
    module, guard = worker_lock_access(binding, directory, identifier)
    guard(identifier + ".lock")
    descriptor = os.open(identifier + ".lock", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
            locked = True
        except BlockingIOError:
            locked = False
        module.verify(parent, identifier, descriptor, digest, binding["contract_sha256"],
                      journal=worker_lock_journal(), guard=guard)
        observed = _inspect_at(parent, identifier) if locked else {"status": "running"}
        if observed["status"] == "absent":
            diagnostic = identifier + "-worker-stderr"
            guard(diagnostic)
            try:
                with open_at(parent, diagnostic) as handle:
                    failed_before_intent = bool(handle.read(1))
            except FileNotFoundError:
                failed_before_intent = False
            if not failed_before_intent:
                observed = {"status": "uncertain", "binding_status": "unverified",
                            "binding_reason": "Worker dispatch has no confirmed outcome and requires reconciliation"}
        if observed["status"] not in ("absent", "running"):
            require(observed.get("binding_status") == "unverified" or
                    observed.get("intent", {}).get("worker_lock_sha256") == digest,
                    "Operation intent does not bind its worker lock")
        module.verify(parent, identifier, descriptor, digest, binding["contract_sha256"],
                      journal=worker_lock_journal(), guard=guard)
        return observed
    finally:
        os.close(descriptor)


def worker_lock_journal():
    return SimpleNamespace(open_at=open_at, read_at=read_at, exists_at=exists_at, publish_at=publish_at)


def worker_launch_matches(launch, expected, launch_path, *, inherited_policy=(), expected_sha256=None, live=True):
    """Accept a legacy launch or verify its immutable controller-binding reference."""
    if not isinstance(launch, dict):
        return False
    if "worker_binding_sha256" not in launch:
        return launch == expected
    digest = launch["worker_binding_sha256"]
    has_lock = "worker_lock_sha256" in launch
    if ({key: value for key, value in launch.items() if key not in ("worker_binding_sha256", "worker_lock_sha256")} != expected
            or not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None
            or (has_lock and (not isinstance(launch["worker_lock_sha256"], str)
                              or re.fullmatch(r"[0-9a-f]{64}", launch["worker_lock_sha256"]) is None))
            or not isinstance(expected.get("policy_contract"), str)):
        return False
    path = Path(launch_path).with_name(expected["id"] + "-worker-binding.json")
    access = policy_access(require_cached=bool(inherited_policy) or expected_sha256 is not None)
    inherited_policy, expected_sha256 = access.state.controller_binding.merge(expected["policy_contract"],
                                                                               inherited_policy, expected_sha256)
    access.guard(expected["policy_contract"], [path], inherited_policy=inherited_policy, expected_sha256=expected_sha256)
    record, actual = read(path)
    binding = access.state.controller_binding.current()
    if live and binding is not None and record != worker_binding_record(expected["id"], binding):
        return False
    guarded_contract = access.state.guard_excluded_paths(Path(expected["policy_contract"]), inherited_policy,
                                                         pinned=bool(inherited_policy))
    if not inherited_policy:
        guarded_contract = guarded_contract.resolve()
    with access.state.capture_open(guarded_contract) as handle:
        contract_digest = hashlib.file_digest(handle, "sha256").hexdigest()
    if expected_sha256 is not None and contract_digest != expected_sha256:
        raise ValueError("Runtime contract changed")
    valid_binding = (actual == digest and isinstance(record, dict)
            and set(record) == {"schema_version", "id", "contract_path", "contract_sha256", "binding_sha256"}
            and record.get("schema_version") == 1 and record.get("id") == expected["id"]
            and record.get("contract_path") == expected["policy_contract"]
            and record.get("contract_sha256") == contract_digest
            and isinstance(record.get("contract_sha256"), str)
            and re.fullmatch(r"[0-9a-f]{64}", record["contract_sha256"]) is not None
            and isinstance(record.get("binding_sha256"), str)
            and re.fullmatch(r"[0-9a-f]{64}", record["binding_sha256"]) is not None)
    if not valid_binding or not has_lock:
        return valid_binding
    if not expected["id"].startswith("auto-preflight-"):
        return False
    lock_path = Path(launch_path).with_name(expected["id"] + "-worker-lock.json")
    access.guard(expected["policy_contract"], [lock_path], inherited_policy=inherited_policy,
                 expected_sha256=expected_sha256)
    lock_record, lock_hash = read(lock_path)
    if (lock_hash != launch["worker_lock_sha256"] or not isinstance(lock_record, dict)
            or set(lock_record) != {"schema_version", "id", "lock", "anchor", "contract_sha256", "device", "inode"}
            or type(lock_record.get("schema_version")) is not int or lock_record["schema_version"] != 1
            or lock_record.get("id") != expected["id"] or lock_record.get("lock") != expected["id"] + ".lock"
            or lock_record.get("anchor") != expected["id"] + "-worker-lock"
            or lock_record.get("contract_sha256") != contract_digest
            or type(lock_record.get("device")) is not int or type(lock_record.get("inode")) is not int):
        return False
    if live:
        if binding is None:
            return False
        with open_directory(Path(launch_path).parent) as parent:
            worker_lock_access(binding, Path(launch_path).parent, expected["id"])
            fd = os.open(expected["id"] + ".lock", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent)
            try:
                verify_worker_lock(parent, Path(launch_path).parent, expected["id"], fd,
                                   launch["worker_lock_sha256"], binding)
            finally:
                os.close(fd)
    return True


def verify_worker_binding(parent, identifier, binding):
    name = identifier + "-worker-binding.json"
    if not exists_at(parent, name):
        return binding is None
    require(binding is not None, "Existing worker requires its original controller binding")
    observed, _ = read_at(parent, name)
    require(observed == worker_binding_record(identifier, binding), "Existing worker controller binding differs")
    return True


def parse_deadline(deadline):
    if deadline is None:
        return None
    if not isinstance(deadline, str):
        raise ValueError("A deadline requires a timestamp")
    try:
        value = datetime.fromisoformat(deadline.replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError("Invalid operation deadline") from error
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Operation deadline requires a timezone")
    return value


def validate_deadline(deadline, locks):
    value = parse_deadline(deadline)
    if value is not None and not locks:
        raise ValueError("A deadline requires a guarded operation")
    return value


def acquire_repository_locks(locks, *, deadline=None):
    if not locks:
        return []
    limit = validate_deadline(deadline, locks)
    descriptors = []
    try:
        with open_directory(repository_locks.directory(create=True)) as parent:
            info = os.fstat(parent)
            require(info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) & 0o077 == 0,
                    "Repository lock directory is not private to this user")
            for lock in locks:
                fd = descriptor_paths.open_shared_file(Path(lock["path"]).name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                                                       0o600, dir_fd=parent)
                descriptors.append(fd)
                info = os.fstat(fd)
                require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid(), "Invalid repository lock file")
                mode = fcntl.LOCK_EX if lock["mode"] == "exclusive" else fcntl.LOCK_SH
                if limit is None:
                    fcntl.flock(fd, mode)
                else:
                    while True:
                        if datetime.now(timezone.utc) >= limit:
                            raise TimeoutError("Operation deadline reached while waiting for repository lock")
                        try:
                            fcntl.flock(fd, mode | fcntl.LOCK_NB)
                            break
                        except BlockingIOError:
                            time.sleep(.1)
        return descriptors
    except BaseException:
        for fd in reversed(descriptors):
            os.close(fd)
        raise


def _execute_locked(parent, identifier, argv, cwd, stdin, locks, lock_fds, policy_contract, deadline, *,
                    operation_fd=None, directory=None, worker_lock_sha256=None):
    """Publish the intent and result while repository locks remain held."""
    request = {"schema_version": 1, "id": identifier, "argv": argv, "cwd": str(cwd),
               "stdin_sha256": hashlib.sha256(stdin.encode()).hexdigest() if stdin is not None else None,
               "locks": locks, "policy_contract": policy_contract, "started_at": now()}
    binding_name = identifier + "-worker-binding.json"
    launch = None
    if exists_at(parent, binding_name):
        binding_record, binding_hash = read_at(parent, binding_name)
        launch, _ = read_at(parent, identifier + "-worker-request.json")
        require(isinstance(binding_record, dict) and isinstance(launch, dict)
                and launch.get("worker_binding_sha256") == binding_hash,
                "Worker request does not bind its controller policy")
        request["worker_binding_sha256"] = binding_hash
    binding_module = sys.modules.get("ship_controller_binding:" + str(Path(__file__).resolve().with_name("controller_binding.py")))
    binding = binding_module.current() if binding_module is not None else None
    has_lock = isinstance(launch, dict) and "worker_lock_sha256" in launch
    require(has_lock == (worker_lock_sha256 is not None)
            and (not has_lock or launch["worker_lock_sha256"] == worker_lock_sha256),
            "Worker request does not match the inherited lock binding")
    if worker_lock_sha256 is not None:
        require(operation_fd is not None and directory is not None, "Worker operation lock is not retained")
        def verify_lock():
            verify_worker_lock(parent, directory, identifier, operation_fd, worker_lock_sha256, binding)
        verify_lock()
        request["worker_lock_sha256"] = worker_lock_sha256
    else:
        verify_lock = None
    if binding_module is not None and binding_module.current() is not None and checks_runner_request(identifier, argv):
        request["binding_handoff_required"] = True
    if deadline is not None:
        request["deadline"] = deadline
    intent, result = identifier + "-intent.json", identifier + "-result.json"
    stdout, stderr = identifier + "-stdout", identifier + "-stderr"
    publish_at(parent, intent, request, before_link=verify_lock)
    _, intent_sha256 = read_at(parent, intent)
    out_fd = os.open(stdout, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
    with os.fdopen(out_fd, "wb") as out:
        err_fd = os.open(stderr, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
        with os.fdopen(err_fd, "wb") as err:
            if verify_lock is not None:
                verify_lock()
            outcome = run_process(argv, cwd, stdin, out, err, locks, lock_fds, parent, identifier, intent_sha256,
                                  policy_contract, deadline)
            out.flush()
            err.flush()
            os.fsync(out.fileno())
            os.fsync(err.fileno())
    observation = {"schema_version": 1, "id": identifier, "intent_sha256": intent_sha256,
                   **outcome, "finished_at": now(),
                   "stdout_sha256": sha256_at(parent, stdout), "stderr_sha256": sha256_at(parent, stderr)}
    if verify_lock is not None:
        verify_lock()
    publish_at(parent, result, observation, before_link=verify_lock)
    return _inspect_at(parent, identifier)


def autonomous_deadline(policy_contract, *, inherited_policy=(), expected_contract_sha256=None):
    """Validate the scheduler's original run binding before enforcing its deadline."""
    contract_path = Path(policy_contract)
    access = policy_access(require_cached=bool(inherited_policy) or expected_contract_sha256 is not None)
    inherited_policy, expected_contract_sha256 = access.state.controller_binding.merge(
        contract_path, inherited_policy, expected_contract_sha256)
    run_path = contract_path.parent / "run.json"
    binding_path = contract_path.parent / "operations" / "scheduler-start.json"
    operations = binding_path.parent
    bound_contract = None
    if expected_contract_sha256 is not None:
        guarded = access.state.guard_excluded_paths(contract_path, inherited_policy, pinned=bool(inherited_policy))
        if not inherited_policy:
            guarded = guarded.resolve()
        bound_contract, digest = read(guarded)
        if digest != expected_contract_sha256 or not isinstance(bound_contract, dict):
            raise ValueError("Autonomous deadline contract changed")
        policies = (*inherited_policy, *access.state.read_policy_input(bound_contract))
        for path in (contract_path, run_path, binding_path, operations, operations / "scheduler.lock",
                     operations / "supervisor-config.json"):
            access.state.guard_excluded_paths(path, policies, pinned=bool(policies))
    else:
        if inherited_policy:
            raise ValueError("Inherited deadline policy requires a bound contract hash")
        access.guard(policy_contract, [contract_path, run_path, binding_path, operations / "scheduler.lock",
                                       operations / "supervisor-config.json"])
        policies = access.state.contract_read_policy(contract_path)
    pinned_contract = access.state.guard_excluded_paths(contract_path, policies, pinned=bool(policies))
    pinned_operations = access.state.guard_excluded_paths(operations, policies, pinned=bool(policies))
    if not policies:
        pinned_contract, pinned_operations = pinned_contract.resolve(), pinned_operations.resolve()
    pinned_run = access.state.guard_excluded_paths(pinned_contract.parent / "run.json", policies, pinned=bool(policies))
    with open_directory(pinned_operations) as directory:
        if not exists_at(directory, binding_path.name):
            if exists_at(directory, "scheduler.lock") or exists_at(directory, "supervisor-config.json"):
                raise ValueError("Autonomous deadline binding is missing")
            return None
    contract, contract_hash = read(pinned_contract)
    if bound_contract is not None and (contract_hash != expected_contract_sha256 or contract != bound_contract):
        raise ValueError("Autonomous deadline contract changed")
    run, run_hash = read(pinned_run)
    binding, _ = read(pinned_operations / "scheduler-start.json")
    policy = contract.get("autonomy") if isinstance(contract, dict) else None
    if not isinstance(policy, dict) or type(policy.get("deadline_seconds")) is not int or policy["deadline_seconds"] <= 0:
        raise ValueError("Invalid autonomous deadline policy")
    started = datetime.fromisoformat(run["started_at"].replace("Z", "+00:00"))
    if started.tzinfo is None or started.utcoffset() is None:
        raise ValueError("Invalid autonomous run start")
    deadline = started + timedelta(seconds=policy["deadline_seconds"])
    if contract.get("autonomy_deadline_at") is not None:
        bound = parse_deadline(contract["autonomy_deadline_at"])
        if bound is None:
            raise ValueError("Invalid autonomous deadline")
        deadline = min(deadline, bound)
    expected = {"schema_version": 1, "run_id": contract.get("run_id"), "contract_path": str(contract_path),
                "contract_sha256": contract_hash, "run_sha256": run_hash, "started_at": run["started_at"],
                "deadline_at": deadline.isoformat()}
    if binding != expected:
        raise ValueError("Autonomous deadline binding changed")
    if bound_contract is not None and file_sha256(pinned_contract) != expected_contract_sha256:
        raise ValueError("Autonomous deadline contract changed")
    return deadline


def checks_runner_request(identifier, argv):
    return (identifier.startswith(("auto-scenario-", "auto-amendment-check-", "auto-gates-", "auto-pre-review-",
                                   "auto-preflight-", "auto-slice-pre-review-")) and len(argv) >= 4
            and argv[:3] == [sys.executable, "-I", "-B"]
            and argv[3] == ".agents/workflows/ship-fix/scripts/ship_run_checks.py")


def write_handoff(descriptor, payload, timeout=10):
    """Send a bounded binding without waiting indefinitely for a stalled reader."""
    os.set_blocking(descriptor, False)
    until = time.monotonic() + timeout
    remaining = memoryview(payload)
    while remaining:
        wait = until - time.monotonic()
        if wait <= 0 or not select.select([], [descriptor], [], wait)[1]:
            raise TimeoutError("Check runner did not consume its binding")
        try:
            remaining = remaining[os.write(descriptor, remaining):]
        except BlockingIOError:
            continue


def run_process(argv, cwd, stdin, out, err, locks, lock_fds, parent, identifier, intent_sha256, policy_contract,
                requested_deadline=None):
    """Execute argv with output redirected to the pinned run directory."""
    deadline = validate_deadline(requested_deadline, locks)
    if (policy_contract is None and (identifier == "slicer" or identifier.startswith("slicer-retry-"))
            and exists_at(parent, "slicer-bootstrap.json")):
        try:
            validate_lock_fds(locks, lock_fds)
            spec = importlib.util.spec_from_file_location("ship_worker_slicer_bootstrap", Path(__file__).with_name("autonomous_slicer.py"))
            slicer = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(slicer)
            slicer.preflight(parent, identifier, argv, str(cwd), stdin, locks, requested_deadline)
        except (ValueError, OSError, KeyError, TypeError) as error:
            return {"exit_code": None, "error": "Slicer preflight failed: " + str(error)}
    trusted_checks_runner = False
    if policy_contract is not None:
        try:
            run_deadline = autonomous_deadline(policy_contract)
            if run_deadline is not None:
                deadline = min(deadline, run_deadline) if deadline is not None else run_deadline
            spec = importlib.util.spec_from_file_location("ship_worker_agent_operation",
                                                          Path(__file__).with_name("agent_operation.py"))
            agent = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(agent)
            validate_lock_fds(locks, lock_fds)
            if identifier.startswith("recovery-probe-") and exists_at(parent, identifier + "-recovery-probe-task.json"):
                probe_spec = importlib.util.spec_from_file_location("ship_worker_recovery_probe", Path(__file__).with_name("recovery_probe.py"))
                probe = importlib.util.module_from_spec(probe_spec)
                probe_spec.loader.exec_module(probe)
                probe.preflight(policy_contract, identifier, argv, str(cwd), stdin, locks, requested_deadline, execution=True)
                # Bound probe execution independently of when its immutable task
                # was prepared, so an unstarted task can survive a controller restart.
                probe_deadline = datetime.now(timezone.utc) + timedelta(seconds=10)
                deadline = min(deadline, probe_deadline) if deadline is not None else probe_deadline
            elif identifier.startswith("auto-scenario-"):
                scenario_spec = importlib.util.spec_from_file_location("ship_worker_scenario", Path(__file__).with_name("autonomous_scenario_operation.py"))
                scenario = importlib.util.module_from_spec(scenario_spec)
                scenario_spec.loader.exec_module(scenario)
                scenario.preflight(policy_contract, identifier, argv, str(cwd), stdin, locks)
                trusted_checks_runner = True
            elif identifier.startswith("auto-amendment-check-") and exists_at(parent, identifier + "-amendment-task.json"):
                check_spec = importlib.util.spec_from_file_location("ship_worker_amendment_check", Path(__file__).with_name("autonomous_amendment_execution.py"))
                check = importlib.util.module_from_spec(check_spec)
                check_spec.loader.exec_module(check)
                check.preflight(policy_contract, identifier, argv, str(cwd), stdin, locks)
                trusted_checks_runner = True
            elif identifier.startswith(("auto-gates-", "auto-pre-review-", "auto-preflight-", "auto-slice-pre-review-")) and exists_at(parent, identifier + "-gate-task.json"):
                gate_file = "autonomous_slice_checks.py" if identifier.startswith("auto-slice-pre-review-") else "autonomous_gates.py"
                gate_spec = importlib.util.spec_from_file_location("ship_worker_gates", Path(__file__).with_name(gate_file))
                gate = importlib.util.module_from_spec(gate_spec)
                gate_spec.loader.exec_module(gate)
                gate.preflight(policy_contract, identifier, argv, str(cwd), stdin, locks)
                trusted_checks_runner = True
            else:
                task = agent.load_task(Path(policy_contract).parent / "operations", identifier)
                if (task["argv"] != argv or task["cwd"] != str(cwd) or task["prompt"] != stdin
                        or task["locks"] != locks):
                    raise ValueError("Agent task differs from the locked operation")
                agent.verify_repair_source(task)
                if identifier.startswith("auto-slice-check-attribution-"):
                    source = Path(__file__).with_name("slice_failed_check_execution.py")
                    agent.runtime_access.guard(policy_contract, [source])
                    check_spec = importlib.util.spec_from_file_location("ship_worker_slice_failed_check", source)
                    check = importlib.util.module_from_spec(check_spec)
                    check_spec.loader.exec_module(check)
                    check.preflight(policy_contract, identifier, task, journal=agent.operation_journal,
                                    runtime=agent.runtime_access)
        except (ValueError, OSError, KeyError, TypeError) as error:
            return {"exit_code": None, "error": "Agent preflight failed: " + str(error)}
    if deadline is not None and datetime.now(timezone.utc) >= deadline:
        return {"exit_code": None, "error": "Autonomous deadline reached before dispatch"}
    binding_module = sys.modules.get("ship_controller_binding:" + str(Path(__file__).resolve().with_name("controller_binding.py")))
    binding = binding_module.current() if binding_module is not None else None
    if trusted_checks_runner and not (len(argv) >= 4 and argv[:3] == [sys.executable, "-I", "-B"]
                                      and argv[3] == ".agents/workflows/ship-fix/scripts/ship_run_checks.py"):
        return {"exit_code": None, "error": "Validated check operation does not use the trusted runner"}
    env = None
    if trusted_checks_runner:
        env = os.environ.copy()
        env.pop("SHIP_CONTROLLER_BINDING_FD", None)
    def launch(extra_fds=(), on_ready=None):
        if lock_fds:
            return process_guard.run(argv, cwd, stdin, out, err, lock_fds, parent, identifier, intent_sha256,
                                     deadline=deadline.isoformat() if deadline is not None else None,
                                     extra_fds=extra_fds, env=env, on_ready=on_ready)
        try:
            process = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                                       stdout=out, stderr=err, start_new_session=True,
                                       pass_fds=tuple(lock_fds) + tuple(extra_fds), env=env)
        except OSError as exc:
            return {"exit_code": None, "error": str(exc)}
        if on_ready is not None:
            try:
                on_ready()
            except BaseException:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
                raise
        process.communicate(input=stdin.encode() if stdin is not None else None)
        return {"exit_code": process.returncode, "error": None}
    if trusted_checks_runner and binding is not None:
        try:
            payload = json.dumps(binding).encode()
            require(len(payload) <= 1048576, "Check runner binding is too large")
            read_fd, write_fd = os.pipe()
        except (OSError, ValueError, TypeError) as error:
            return {"exit_code": None, "error": "Check runner binding preparation failed: " + str(error)}
        descriptors = [read_fd, write_fd]
        def send_binding():
            os.close(descriptors[0])
            descriptors[0] = None
            try:
                write_handoff(descriptors[1], payload)
                access = policy_access(require_cached=True)
                directory = Path(policy_contract).parent / "operations"
                publish_at(parent, identifier + "-handoff-complete.json", {"schema_version": 1, "id": identifier,
                    "intent_sha256": intent_sha256,
                    "binding_sha256": worker_binding_record(identifier, binding)["binding_sha256"]},
                    guard=lambda name: access.guard(policy_contract, [directory / name]))
            except OSError as error:
                # This marker is not a retry authorization: the child may
                # already have executed even though transfer failed.
                marker = identifier + "-handoff-failure.json"
                access = policy_access(require_cached=True)
                directory = Path(policy_contract).parent / "operations"
                publish_at(parent, marker, {"schema_version": 1, "id": identifier,
                    "intent_sha256": intent_sha256, "reason": str(error)},
                    guard=lambda name: access.guard(policy_contract, [directory / name]))
                raise
            finally:
                os.close(descriptors[1])
                descriptors[1] = None
        env["SHIP_CONTROLLER_BINDING_FD"] = str(read_fd)
        try:
            return launch((read_fd,), send_binding)
        finally:
            for descriptor in descriptors:
                if descriptor is not None:
                    os.close(descriptor)
    return launch()


def validate_lock_fds(locks, descriptors):
    if len(locks) != len(descriptors):
        raise ValueError("Agent operation is missing a repository lock")
    for lock, descriptor in zip(locks, descriptors):
        if not os.path.samestat(os.stat(lock["path"], follow_symlinks=False), os.fstat(descriptor)):
            raise ValueError("Repository lock changed before agent dispatch")


def require_not_retired(parent, identifier):
    """Reject a logical attempt retired before intent while its dispatch lock is held."""
    suffixes = (("auto-amendment-check-", "-amendment-retry.json"),
                ("auto-matrix-refresh-", "-matrix-retry.json"),
                ("auto-checker-", "-phase-retry.json"), ("auto-amendment-probe-", "-phase-retry.json"),
                ("auto-review-", "-phase-retry.json"), ("auto-slice-review-", "-phase-retry.json"),
                ("auto-preflight-", "-gate-retry.json"), ("auto-pre-review-", "-gate-retry.json"),
                ("auto-gates-", "-gate-retry.json"), ("auto-slice-pre-review-", "-gate-retry.json"),
                ("auto-scenario-", "-scenario-retired.json"),
                ("auto-implement-", "-author-retired.json"),
                ("auto-slice-implement-", "-slice-author-retired.json"), ("auto-repair-", "-repair-retired.json"),
                ("auto-gate-repair-", "-gate-author-retired.json"), ("auto-plan-gap-", "-gate-author-retired.json"),
                ("auto-slice-repair-", "-slice-repair-retired.json"),
                ("auto-slice-gate-fix-", "-slice-gate-retired.json"),
                ("auto-slice-plan-gap-", "-slice-gap-retired.json"),
                ("auto-slice-failed-check-", "-slice-gap-retired.json"),
                ("auto-slice-repo-repair-", "-slice-repo-retired.json"))
    if any(identifier.startswith(prefix) and exists_at(parent, identifier + suffix) for prefix, suffix in suffixes):
        raise ValueError("Operation attempt has already been retired")
    if re.fullmatch(r"bootstrap-[1-4]", identifier) and exists_at(parent, identifier + "-worker-retired.json"):
        raise ValueError("Operation attempt has already been retired")


def start_worker(directory, identifier, argv, cwd, stdin=None, locks=None, *, policy_contract=None, deadline=None):
    """Start a separate worker that survives the requesting process exiting.

    The operation lock is acquired before spawning and inherited by the worker.
    Re-entry returns None while the matching operation is already running or
    recorded. Input is sent through a pipe and only its digest is stored.
    """
    locks = [] if locks is None else locks
    validate_deadline(deadline, locks)
    guard_operation(policy_contract, directory, identifier, cwd)
    validate_request(directory, identifier, argv, cwd, stdin, locks)
    directory = Path(directory)
    launch_path = directory / (identifier + "-worker-request.json")
    launch = {"schema_version": 1, "id": identifier, "argv": argv, "cwd": str(cwd),
              "stdin_sha256": hashlib.sha256(stdin.encode()).hexdigest() if stdin is not None else None,
              "locks": locks, "policy_contract": policy_contract}
    request = {"directory": str(directory), "identifier": identifier, "argv": argv,
               "cwd": str(cwd), "stdin": stdin, "locks": locks, "policy_contract": policy_contract}
    access = policy_access()
    binding = access.state.controller_binding.current()
    if binding is not None:
        require(policy_contract == binding["contract_path"] and binding["contract_sha256"] is not None,
                "Worker requires the selected controller contract")
        request["controller_binding"] = binding
        launch["worker_binding_sha256"] = worker_binding_record_hash(worker_binding_record(identifier, binding))
    if deadline is not None:
        launch["deadline"] = deadline
        request["deadline"] = deadline
    # A worker can fail before publishing an intent (for example while acquiring
    # a repository lock). Preserve that diagnostic instead of leaving an
    # indistinguishable, permanently absent operation.
    with open_directory(directory) as parent:
        targeted = binding is not None and identifier.startswith("auto-preflight-")
        recorded_launch = read_at(parent, launch_path.name)[0] if exists_at(parent, launch_path.name) else None
        new_identity = targeted and (recorded_launch is None or
                                     isinstance(recorded_launch, dict) and "worker_lock_sha256" in recorded_launch)
        identity_module = identity_guard = None
        if new_identity:
            guard_bound_worker_imports(access, binding)
            identity_module, identity_guard = worker_lock_access(binding, directory, identifier)
            partial = any(exists_at(parent, identifier + suffix) for suffix in ("-worker-lock", "-worker-lock.json"))
        else:
            partial = False
        if partial or (isinstance(recorded_launch, dict) and "worker_lock_sha256" in recorded_launch):
            try:
                lock_fd = os.open(identifier + ".lock", os.O_RDWR | os.O_NOFOLLOW, dir_fd=parent)
            except FileNotFoundError as error:
                raise ValueError("Worker lock publication requires reconciliation") from error
        else:
            lock_fd = descriptor_paths.open_shared_file(identifier + ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                                                        0o600, dir_fd=parent)
        try:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if not exists_at(parent, launch_path.name):
                    # The lock owner has not yet published its request.  Do not
                    # guess its identity or start a second worker; the next
                    # observation will reconcile the published request.
                    return None
                require(verify_worker_binding(parent, identifier, binding),
                        "Existing worker has no verifiable controller binding")
                existing, _ = read_at(parent, launch_path.name)
                if isinstance(existing, dict) and "worker_lock_sha256" in existing:
                    verify_worker_lock(parent, directory, identifier, lock_fd, existing["worker_lock_sha256"], binding)
                    existing = {key: value for key, value in existing.items() if key != "worker_lock_sha256"}
                if existing != launch:
                    raise ValueError("Operation ID already belongs to a different worker request")
                return None
            binding_name = identifier + "-worker-binding.json"
            bound = verify_worker_binding(parent, identifier, binding)
            existing = _inspect_at(parent, identifier)
            if new_identity and partial and not exists_at(parent, launch_path.name):
                raise ValueError("Worker lock publication requires reconciliation")
            if not bound:
                historical = ("-worker-request.json", "-intent.json", "-result.json", "-process.json",
                              "-process-end.json", "-stdout", "-stderr", "-worker-stderr")
                require(existing["status"] == "absent" and not any(exists_at(parent, identifier + suffix)
                                                                    for suffix in historical),
                        "Existing worker has no verifiable controller binding")
                require_not_retired(parent, identifier)
                publish_at(parent, binding_name, worker_binding_record(identifier, binding),
                           guard=lambda name: access.guard(binding["contract_path"], [directory / name]))
            if existing["status"] != "absent":
                require_same_request(existing["intent"], argv, cwd, stdin, locks, policy_contract, deadline)
                if binding is not None:
                    require(exists_at(parent, launch_path.name), "Existing worker request is missing")
                    recorded_launch, _ = read_at(parent, launch_path.name)
                    if isinstance(recorded_launch, dict) and "worker_lock_sha256" in recorded_launch:
                        digest = recorded_launch["worker_lock_sha256"]
                        verify_worker_lock(parent, directory, identifier, lock_fd, digest, binding)
                        require(existing["intent"].get("worker_lock_sha256") == digest,
                                "Operation intent does not bind its worker lock")
                        recorded_launch = {key: value for key, value in recorded_launch.items() if key != "worker_lock_sha256"}
                    require(recorded_launch == launch and existing["intent"].get("worker_binding_sha256")
                            == launch["worker_binding_sha256"],
                            "Existing worker has no verifiable controller binding")
                return None
            require_not_retired(parent, identifier)
            if new_identity:
                if exists_at(parent, launch_path.name):
                    recorded_launch, _ = read_at(parent, launch_path.name)
                    require(isinstance(recorded_launch, dict) and "worker_lock_sha256" in recorded_launch,
                            "Worker lock publication requires reconciliation")
                    verify_worker_lock(parent, directory, identifier, lock_fd, recorded_launch["worker_lock_sha256"], binding)
                    require({key: value for key, value in recorded_launch.items() if key != "worker_lock_sha256"} == launch,
                            "Operation ID already belongs to a different worker request")
                    raise ValueError("Worker dispatch has no confirmed outcome and requires reconciliation")
                require(not partial, "Worker lock publication requires reconciliation")
                def verify_new_worker():
                    require_not_retired(parent, identifier)
                    suffixes = ("-worker-request.json", "-intent.json", "-result.json", "-process.json",
                                "-process-end.json", "-stdout", "-stderr", "-worker-stderr",
                                "-handoff-failure.json", "-handoff-complete.json")
                    require(not any(exists_at(parent, identifier + suffix) for suffix in suffixes),
                            "Worker lock publication requires reconciliation")
                digest = identity_module.create(parent, identifier, lock_fd, binding["contract_sha256"],
                                                journal=worker_lock_journal(), guard=identity_guard,
                                                verify_new=verify_new_worker)
                launch["worker_lock_sha256"] = digest
                request["worker_lock_sha256"] = digest
            try:
                before_link = (lambda: verify_worker_lock(parent, directory, identifier, lock_fd, digest, binding)
                               if new_identity else None)
                publish(launch_path, launch, policy_contract=policy_contract, before_link=before_link)
            except FileExistsError:
                existing, _ = read_at(parent, launch_path.name)
                if existing != launch:
                    raise ValueError("Operation ID already belongs to a different worker request")
            request["inherited_lock"] = lock_fd
            payload = json.dumps(request).encode()
            fd = descriptor_paths.open_shared_file(identifier + "-worker-stderr",
                                                   os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK,
                                                   0o600, dir_fd=parent)
            try:
                info = os.fstat(fd)
                require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1
                        and stat.S_IMODE(info.st_mode) & 0o077 == 0,
                        "Invalid operation worker diagnostic file")
                if new_identity:
                    verify_worker_lock(parent, directory, identifier, lock_fd, digest, binding)
                worker = subprocess.Popen([sys.executable, "-I", "-B", str(Path(__file__).resolve())],
                                          stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=fd,
                                          start_new_session=True, pass_fds=(lock_fd,))
            finally:
                os.close(fd)
            try:
                worker.stdin.write(payload)
                worker.stdin.close()
            except BaseException:
                worker.terminate()
                worker.wait()
                raise
            return worker
        finally:
            os.close(lock_fd)


def main():
    request = json.load(sys.stdin)
    binding = request.get("controller_binding")
    if binding is None:
        return execute(request["directory"], request["identifier"], request["argv"], request["cwd"], request.get("stdin"),
                       request.get("locks"), request.get("policy_contract"), inherited_lock=request.get("inherited_lock"),
                       deadline=request.get("deadline"), worker_lock_sha256=request.get("worker_lock_sha256"))
    access_spec = importlib.util.spec_from_file_location("ship_worker_binding_access", Path(__file__).with_name("runtime_access.py"))
    access = importlib.util.module_from_spec(access_spec)
    access_spec.loader.exec_module(access)
    require(isinstance(binding, dict) and set(binding) == {"contract_path", "contract_sha256", "inherited_policy"}
            and binding["contract_path"] == request.get("policy_contract")
            and isinstance(binding["contract_sha256"], str)
            and re.fullmatch(r"[0-9a-f]{64}", binding["contract_sha256"]), "Invalid worker controller binding")
    policies = access.normalize_policy(binding["inherited_policy"])
    with access.state.controller_binding.scope(binding["contract_path"], policies, binding["contract_sha256"]):
        directory = Path(request["directory"])
        access.guard(binding["contract_path"], [directory / (request["identifier"] + "-worker-binding.json")])
        with open_directory(directory) as parent:
            require(verify_worker_binding(parent, request["identifier"], access.state.controller_binding.current()),
                    "Worker controller binding is missing")
        return execute(request["directory"], request["identifier"], request["argv"], request["cwd"], request.get("stdin"),
                       request.get("locks"), request.get("policy_contract"), inherited_lock=request.get("inherited_lock"),
                       deadline=request.get("deadline"), worker_lock_sha256=request.get("worker_lock_sha256"))


if __name__ == "__main__":
    main()
