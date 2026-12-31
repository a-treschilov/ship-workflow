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
import stat
import subprocess
import sys
import time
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


def open_directory(path):
    return descriptor_paths.open_directory(path, require=require)


def open_regular(path):
    return descriptor_paths.capture_open(Path(path), open_directory=open_directory, require=require)


def now():
    return datetime.now(timezone.utc).isoformat()


def publish(path, value, *, policy_contract=None):
    """Publish complete JSON exactly once, including across interrupted writes."""
    guard = None
    if policy_contract is not None:
        access_spec = importlib.util.spec_from_file_location("ship_publish_runtime_access", Path(__file__).with_name("runtime_access.py"))
        access = importlib.util.module_from_spec(access_spec)
        access_spec.loader.exec_module(access)
        access.guard(policy_contract, [path, path.parent])
        guard = lambda name: access.guard(policy_contract, [path.parent / name])
    with open_directory(path.parent) as directory:
        publish_at(directory, path.name, value, guard=guard)


def publish_at(directory, name, value, *, guard=None):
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
    access_spec = importlib.util.spec_from_file_location("ship_runtime_access", Path(__file__).with_name("runtime_access.py"))
    access = importlib.util.module_from_spec(access_spec)
    access_spec.loader.exec_module(access)
    root = Path(directory)
    suffixes = (".lock", "-intent.json", "-result.json", "-process.json", "-process-end.json", "-stdout", "-stderr",
                "-worker-stderr", "-worker-request.json")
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
    if identifier.startswith("auto-slice-plan-gap-"):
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


def _inspect_at(directory, identifier):
    intent, result = identifier + "-intent.json", identifier + "-result.json"
    stdout, stderr = identifier + "-stdout", identifier + "-stderr"
    if not exists_at(directory, intent):
        return {"status": "absent"}
    request, intent_sha256 = read_at(directory, intent)
    if not isinstance(request, dict):
        raise ValueError("Invalid operation intent")
    if not exists_at(directory, result):
        uncertain = {"status": "uncertain", "intent": request, "intent_sha256": intent_sha256}
        process_name, end_name = identifier + "-process.json", identifier + "-process-end.json"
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
        if sha256_at(directory, path) != observation.get(key):
            raise ValueError("Operation output changed after publication")
    return {"status": "finished", "intent": request, "result": observation}


def inspect(directory, identifier):
    """Report a running worker separately from an interrupted observation."""
    operation_paths(directory, identifier)
    with open_directory(directory) as parent:
        try:
            fd = os.open(identifier + ".lock", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent)
        except FileNotFoundError:
            return _inspect_at(parent, identifier)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return {"status": "running"}
            try:
                return _inspect_at(parent, identifier)
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def execute(directory, identifier, argv, cwd, stdin=None, locks=None, policy_contract=None, *, inherited_lock=None,
            deadline=None):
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
            fd = descriptor_paths.open_shared_file(identifier + ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                                                   0o600, dir_fd=parent)
        else:
            require(type(inherited_lock) is int and inherited_lock >= 3, "Invalid inherited operation lock")
            fd = inherited_lock
            named = os.stat(identifier + ".lock", dir_fd=parent, follow_symlinks=False)
            require(stat.S_ISREG(named.st_mode) and os.path.samestat(named, os.fstat(fd)),
                    "Inherited operation lock was replaced")
        try:
            return _execute_with_lock(parent, fd, identifier, argv, cwd, stdin, locks, policy_contract, deadline)
        finally:
            os.close(fd)


def _execute_with_lock(parent, fd, identifier, argv, cwd, stdin, locks, policy_contract, deadline):
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        existing = _inspect_at(parent, identifier)
        if existing["status"] != "absent":
            require_same_request(existing["intent"], argv, cwd, stdin, locks, policy_contract, deadline)
            return existing
        require_not_retired(parent, identifier)
        lock_fds = acquire_repository_locks(locks, deadline=deadline)
        try:
            return _execute_locked(parent, identifier, argv, cwd, stdin, locks, lock_fds, policy_contract, deadline)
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


def _execute_locked(parent, identifier, argv, cwd, stdin, locks, lock_fds, policy_contract, deadline):
    """Publish the intent and result while repository locks remain held."""
    request = {"schema_version": 1, "id": identifier, "argv": argv, "cwd": str(cwd),
               "stdin_sha256": hashlib.sha256(stdin.encode()).hexdigest() if stdin is not None else None,
               "locks": locks, "policy_contract": policy_contract, "started_at": now()}
    if deadline is not None:
        request["deadline"] = deadline
    intent, result = identifier + "-intent.json", identifier + "-result.json"
    stdout, stderr = identifier + "-stdout", identifier + "-stderr"
    publish_at(parent, intent, request)
    _, intent_sha256 = read_at(parent, intent)
    out_fd = os.open(stdout, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
    with os.fdopen(out_fd, "wb") as out:
        err_fd = os.open(stderr, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
        with os.fdopen(err_fd, "wb") as err:
            outcome = run_process(argv, cwd, stdin, out, err, locks, lock_fds, parent, identifier, intent_sha256,
                                  policy_contract, deadline)
            out.flush()
            err.flush()
            os.fsync(out.fileno())
            os.fsync(err.fileno())
    observation = {"schema_version": 1, "id": identifier, "intent_sha256": intent_sha256,
                   **outcome, "finished_at": now(),
                   "stdout_sha256": sha256_at(parent, stdout), "stderr_sha256": sha256_at(parent, stderr)}
    publish_at(parent, result, observation)
    return _inspect_at(parent, identifier)


def autonomous_deadline(policy_contract):
    """Validate the scheduler's original run binding before enforcing its deadline."""
    contract_path = Path(policy_contract)
    access_spec = importlib.util.spec_from_file_location("ship_deadline_access", Path(__file__).with_name("runtime_access.py"))
    access = importlib.util.module_from_spec(access_spec)
    access_spec.loader.exec_module(access)
    run_path = contract_path.parent / "run.json"
    binding_path = contract_path.parent / "operations" / "scheduler-start.json"
    operations = binding_path.parent
    access.guard(policy_contract, [contract_path, run_path, binding_path, operations / "scheduler.lock",
                                   operations / "supervisor-config.json"])
    policies = access.state.contract_read_policy(contract_path)
    pinned_contract = access.state.guard_excluded_paths(contract_path, policies, pinned=bool(policies))
    pinned_operations = access.state.guard_excluded_paths(operations, policies, pinned=bool(policies))
    if not policies:
        pinned_contract, pinned_operations = pinned_contract.resolve(), pinned_operations.resolve()
    with open_directory(pinned_operations) as directory:
        if not exists_at(directory, binding_path.name):
            if exists_at(directory, "scheduler.lock") or exists_at(directory, "supervisor-config.json"):
                raise ValueError("Autonomous deadline binding is missing")
            return None
    contract, contract_hash = read(pinned_contract)
    run, run_hash = read(pinned_contract.parent / "run.json")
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
    return deadline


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
            elif identifier.startswith("auto-amendment-check-") and exists_at(parent, identifier + "-amendment-task.json"):
                check_spec = importlib.util.spec_from_file_location("ship_worker_amendment_check", Path(__file__).with_name("autonomous_amendment_execution.py"))
                check = importlib.util.module_from_spec(check_spec)
                check_spec.loader.exec_module(check)
                check.preflight(policy_contract, identifier, argv, str(cwd), stdin, locks)
            elif identifier.startswith(("auto-gates-", "auto-pre-review-", "auto-preflight-", "auto-slice-pre-review-")) and exists_at(parent, identifier + "-gate-task.json"):
                gate_file = "autonomous_slice_checks.py" if identifier.startswith("auto-slice-pre-review-") else "autonomous_gates.py"
                gate_spec = importlib.util.spec_from_file_location("ship_worker_gates", Path(__file__).with_name(gate_file))
                gate = importlib.util.module_from_spec(gate_spec)
                gate_spec.loader.exec_module(gate)
                gate.preflight(policy_contract, identifier, argv, str(cwd), stdin, locks)
            else:
                task = agent.load_task(Path(policy_contract).parent / "operations", identifier)
                if (task["argv"] != argv or task["cwd"] != str(cwd) or task["prompt"] != stdin
                        or task["locks"] != locks):
                    raise ValueError("Agent task differs from the locked operation")
                agent.verify_repair_source(task)
        except (ValueError, OSError, KeyError, TypeError) as error:
            return {"exit_code": None, "error": "Agent preflight failed: " + str(error)}
    if deadline is not None and datetime.now(timezone.utc) >= deadline:
        return {"exit_code": None, "error": "Autonomous deadline reached before dispatch"}
    if lock_fds:
        return process_guard.run(argv, cwd, stdin, out, err, lock_fds, parent, identifier, intent_sha256,
                                 deadline=deadline.isoformat() if deadline is not None else None)
    try:
        process = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                                   stdout=out, stderr=err, start_new_session=True, pass_fds=tuple(lock_fds))
    except OSError as exc:
        return {"exit_code": None, "error": str(exc)}
    process.communicate(input=stdin.encode() if stdin is not None else None)
    return {"exit_code": process.returncode, "error": None}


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
    if deadline is not None:
        launch["deadline"] = deadline
        request["deadline"] = deadline
    # A worker can fail before publishing an intent (for example while acquiring
    # a repository lock). Preserve that diagnostic instead of leaving an
    # indistinguishable, permanently absent operation.
    with open_directory(directory) as parent:
        lock_fd = descriptor_paths.open_shared_file(identifier + ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                                                    0o600, dir_fd=parent)
        try:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if exists_at(parent, launch_path.name):
                    existing, _ = read_at(parent, launch_path.name)
                    if existing != launch:
                        raise ValueError("Operation ID already belongs to a different worker request")
                return None
            existing = _inspect_at(parent, identifier)
            if existing["status"] != "absent":
                require_same_request(existing["intent"], argv, cwd, stdin, locks, policy_contract, deadline)
                return None
            require_not_retired(parent, identifier)
            try:
                publish(launch_path, launch, policy_contract=policy_contract)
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
    execute(request["directory"], request["identifier"], request["argv"], request["cwd"], request.get("stdin"),
            request.get("locks"), request.get("policy_contract"), inherited_lock=request.get("inherited_lock"),
            deadline=request.get("deadline"))


if __name__ == "__main__":
    main()
