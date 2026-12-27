"""Detached control loop for the partially implemented autonomous scheduler.

This internal API does not bootstrap contracts or implement every lifecycle
stage. Stopping the controller does not kill a running guarded operation.
"""

from datetime import datetime, timedelta, timezone
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import select
import stat
import subprocess
import sys
import threading
import time
import traceback


def load(name):
    spec = importlib.util.spec_from_file_location("ship_supervisor_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


schedule = load("autonomous_schedule")
journal = schedule.journal
runtime = schedule.runtime
workflow = schedule.workflow


def attribution_observation_request(record):
    """Select only the exact persisted integrated-check attribution operation."""
    if not isinstance(record, dict) or record.get("stage") != "slice-check-attribution":
        return None
    identifier, failed, repo = record.get("phase_id"), record.get("failed_phase_id"), record.get("repo")
    if not isinstance(identifier, str) or not isinstance(failed, str) or not isinstance(repo, str) or not repo:
        return None
    match = re.fullmatch(r"auto-slice-check-attribution-([0-9a-f]{64})-[0-9a-f]{64}", identifier)
    if not match:
        return None
    failed_match = re.fullmatch(r"auto-(pre-review|gates)-" + match.group(1) + r"(?:-retry-[1-9][0-9]*)?", failed)
    if not failed_match:
        return None
    kind = failed_match.group(1)
    if record.get("check_stage") not in (None, kind):
        return None
    return {"repo": repo, "kind": kind, "phase_id": identifier, "failed_phase_id": failed}


def deadline_elapsed(value):
    if value is None:
        return False
    try:
        parsed = journal.parse_deadline(value)
        return parsed is None or datetime.now(timezone.utc) >= parsed
    except (ValueError, TypeError, OverflowError):
        return True


def paths(contract, *, inherited_policy=(), expected_sha256=None):
    contract = Path(contract)
    if not contract.is_absolute() or contract.name != "contract.json":
        raise ValueError("Supervisor requires an absolute contract.json path")
    directory = contract.parent / "operations"
    names = ("supervisor.lock", "supervisor-control.lock", "supervisor-request.lock", "supervisor-guard.lock", "supervisor-guard-binding.json", "supervisor-stop.json", "supervisor-status.json",
             "supervisor-config.json", "supervisor-stderr", "scheduler-start.json")
    runtime.guard(contract, [directory, *(directory / name for name in names)], inherited_policy=inherited_policy,
                  expected_sha256=expected_sha256)
    return directory


def lock_file(directory, name):
    fd = journal.descriptor_paths.open_shared_file(name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) & 0o077):
        os.close(fd)
        raise ValueError("Invalid supervisor control file")
    return fd


def verify_controller_lock(directory, fd):
    info = os.fstat(fd)
    named = os.stat("supervisor.lock", dir_fd=directory, follow_symlinks=False)
    if not stat.S_ISREG(named.st_mode) or not os.path.samestat(info, named):
        raise ValueError("Supervisor lock was replaced")
    if not journal.exists_at(directory, "supervisor-config.json"):
        return
    config, _ = journal.read_at(directory, "supervisor-config.json")
    if (not isinstance(config, dict) or config.get("lock_device") != info.st_dev
            or config.get("lock_inode") != info.st_ino):
        raise ValueError("Supervisor lock was replaced")


def verify_control_lock(directory, fd):
    info = os.fstat(fd)
    named = os.stat("supervisor-control.lock", dir_fd=directory, follow_symlinks=False)
    if not stat.S_ISREG(named.st_mode) or not os.path.samestat(info, named):
        raise ValueError("Supervisor control lock was replaced")
    if not journal.exists_at(directory, "supervisor-config.json"):
        return
    config, _ = journal.read_at(directory, "supervisor-config.json")
    if (not isinstance(config, dict) or config.get("control_device") != info.st_dev
            or config.get("control_inode") != info.st_ino):
        raise ValueError("Supervisor control lock was replaced")


def acquire_request_lock(directory):
    """Serialize short start/stop decisions without waiting behind a controller step."""
    fd = lock_file(directory, "supervisor-request.lock")
    try:
        until = time.monotonic() + 2
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= until:
                    raise TimeoutError("Supervisor request lock is busy")
                time.sleep(.02)
        verify_request_lock(directory, fd)
        return fd
    except BaseException:
        os.close(fd)
        raise


def verify_request_lock(directory, fd):
    named = os.stat("supervisor-request.lock", dir_fd=directory, follow_symlinks=False)
    if not stat.S_ISREG(named.st_mode) or not os.path.samestat(named, os.fstat(fd)):
        raise ValueError("Supervisor request lock was replaced")


def verify_guard_lock(directory, fd):
    named = os.stat("supervisor-guard.lock", dir_fd=directory, follow_symlinks=False)
    if not stat.S_ISREG(named.st_mode) or not os.path.samestat(named, os.fstat(fd)):
        raise ValueError("Supervisor guard lock was replaced")
    if journal.exists_at(directory, "supervisor-guard-binding.json"):
        binding, _ = journal.read_at(directory, "supervisor-guard-binding.json")
        if binding != {"schema_version": 1, "device": named.st_dev, "inode": named.st_ino}:
            raise ValueError("Supervisor guard lock was replaced")
    if journal.exists_at(directory, "supervisor-config.json"):
        config, _ = journal.read_at(directory, "supervisor-config.json")
        if not isinstance(config, dict):
            raise ValueError("Invalid supervisor configuration")
        if "guard_device" in config or "guard_inode" in config:
            if (config.get("guard_device") != named.st_dev or config.get("guard_inode") != named.st_ino
                    or not journal.exists_at(directory, "supervisor-guard-binding.json")):
                raise ValueError("Supervisor guard lock was replaced")


def publish_stop(parent, directory, contract):
    try:
        journal.publish_at(parent, "supervisor-stop.json", {"requested_at": datetime.now(timezone.utc).isoformat()},
                           guard=lambda name: runtime.guard(contract, [directory / name]))
    except FileExistsError:
        existing, _ = journal.read_at(parent, "supervisor-stop.json")
        if not isinstance(existing, dict) or not isinstance(existing.get("requested_at"), str):
            raise ValueError("Invalid supervisor stop request")


def atomic_status(directory, directory_path, contract, value, *, inherited_policy=(), expected_sha256=None):
    name = ".supervisor-" + secrets.token_hex(16) + ".tmp"
    runtime.guard(contract, [directory_path / name, directory_path / "supervisor-status.json"],
                  inherited_policy=inherited_policy, expected_sha256=expected_sha256)
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, "supervisor-status.json", src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        try:
            os.unlink(name, dir_fd=directory)
        except FileNotFoundError:
            pass


def retain_unresolved_attribution(directory, record):
    if not journal.exists_at(directory, "supervisor-status.json"):
        return record
    previous, _ = journal.read_at(directory, "supervisor-status.json")
    if journal.unresolved_attribution_status(previous, include_running=True) is None:
        return record
    return {**record, "last_result": previous, "reconciliation_required": True, "next_action": "observe"}


def start(project_root, contract_path, host, executable, *, expected_status=None, expected_contract_sha256=None,
          inherited_policy=()):
    """Start one detached controller for an already prepared autonomous contract."""
    project, contract = Path(project_root), Path(contract_path)
    if not project.is_absolute() or host not in {"codex", "claude"} or not Path(executable).is_absolute():
        raise ValueError("Supervisor requires an absolute project and executable and an identified host")
    directory = paths(contract, inherited_policy=inherited_policy, expected_sha256=expected_contract_sha256)
    guard = Path(__file__).resolve().with_name("supervisor_guard.py")
    emergency = Path(__file__).resolve().with_name("supervisor_emergency_guard.py")
    recovery = Path(__file__).resolve().with_name("supervisor_guard_recovery.py")
    anchor = Path(__file__).resolve().with_name("supervisor_anchor.py")
    runtime.guard(contract, [project, Path(executable), Path(__file__).resolve(), Path(sys.executable), guard, emergency, recovery, anchor],
                  inherited_policy=inherited_policy, expected_sha256=expected_contract_sha256)
    if not guard.is_file() or not emergency.is_file() or not recovery.is_file() or not anchor.is_file():
        raise ValueError("Supervisor deadline guard is missing")
    if expected_contract_sha256 is not None and journal.file_sha256(contract) != expected_contract_sha256:
        raise ValueError("Bootstrap target contract changed before controller validation")
    value = workflow.contract(str(contract), inherited_policy=inherited_policy, expected_sha256=expected_contract_sha256)
    if value.get("autonomy") is not None:
        schedule.require_review_policy(value)
    with workflow.state.open_directory(directory, create=True) as parent:
        request = acquire_request_lock(parent)
        try:
            control = lock_file(parent, "supervisor-control.lock")
        except BaseException:
            os.close(request)
            raise
        try:
            verify_control_lock(parent, control)
            try:
                fcntl.flock(control, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise ValueError("Supervisor is already running") from error
            verify_control_lock(parent, control)
            try:
                lock = lock_file(parent, "supervisor.lock")
                try:
                    verify_controller_lock(parent, lock)
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError as error:
                        raise ValueError("Supervisor is already running") from error
                    if journal.exists_at(parent, "supervisor-status.json"):
                        saved, _ = journal.read_at(parent, "supervisor-status.json")
                        if isinstance(saved, dict) and saved.get("reconciliation_required") is True:
                            os.close(lock)
                            return saved
                        if (isinstance(saved, dict) and saved.get("status") == "stopped"
                                and journal.unresolved_attribution_status(saved, include_running=True) is not None):
                            os.close(lock)
                            return {**saved, "reconciliation_required": True, "next_action": "observe",
                                    "reason": "Attribution resume requires the original controller policy binding"}
                        if (journal.unresolved_attribution_status(saved) is not None
                                or (isinstance(saved, dict) and saved.get("status") != "stopped" and
                                    journal.unresolved_attribution_status(saved, include_running=True) is not None)):
                            os.close(lock)
                            return {**saved, "reconciliation_required": True, "next_action": "observe"}
                    if expected_status is not None:
                        previous = (expected_status.get("last_result") if expected_status.get("status") == "interrupted"
                                    else None if expected_status.get("status") == "not-started" else expected_status)
                        current = (journal.read_at(parent, "supervisor-status.json")[0]
                                   if journal.exists_at(parent, "supervisor-status.json") else None)
                        if current != previous:
                            os.close(lock)
                            if isinstance(current, dict) and current.get("status") in {"blocked", "stopped", "completed"}:
                                return current
                            return {"status": "uncertain", "reason": "Controller status changed before start",
                                    "last_result": current}
                    if (expected_contract_sha256 is not None
                            and workflow.guarded_sha(contract, value) != expected_contract_sha256):
                        raise ValueError("Bootstrap target contract changed before controller start")
                    guard_lock = lock_file(parent, "supervisor-guard.lock")
                    try:
                        try:
                            fcntl.flock(guard_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError as error:
                            raise ValueError("Supervisor is already running") from error
                        verify_guard_lock(parent, guard_lock)
                        guard_info = os.fstat(guard_lock)
                        try:
                            journal.publish_at(parent, "supervisor-guard-binding.json",
                                {"schema_version": 1, "device": guard_info.st_dev, "inode": guard_info.st_ino},
                                guard=lambda name: runtime.guard(contract, [directory / name], inherited_policy=inherited_policy,
                                                                 expected_sha256=expected_contract_sha256))
                        except FileExistsError:
                            verify_guard_lock(parent, guard_lock)
                    finally:
                        os.close(guard_lock)
                    if journal.exists_at(parent, "supervisor-stop.json"):
                        os.unlink("supervisor-stop.json", dir_fd=parent)
                    verify_request_lock(parent, request)
                except BaseException:
                    os.close(lock)
                    raise
            finally:
                os.close(request)
                request = None
            try:
                history = load("supervisor_guard_recovery").inspect(contract, expected_contract_sha256 or workflow.guarded_sha(contract, value),
                            workflow=workflow, journal=journal, runtime=runtime, inherited_policy=inherited_policy)
                if history["attempts"] > history["limit"]:
                    raise ValueError("Supervisor deadline guard retries exhausted")
                deadline = schedule.binding(contract, value, datetime.now(timezone.utc), inherited_policy=inherited_policy,
                                            expected_contract_sha256=expected_contract_sha256)
                if datetime.now(timezone.utc) >= deadline:
                    raise ValueError("Autonomous deadline reached")
                if not journal.exists_at(parent, "supervisor-config.json"):
                    if not Path(executable).is_file() or not os.access(executable, os.X_OK):
                        raise ValueError("Selected host executable is missing or not executable")
                    schedule.review.ensure_models(project, contract, host, inherited_policy=inherited_policy,
                                                  expected_contract_sha256=expected_contract_sha256)
                config = {"schema_version": 1, "project_root": str(project), "contract_path": str(contract),
                          "contract_sha256": workflow.guarded_sha(contract, value), "host": host,
                          "executable": executable, "lock_device": os.fstat(lock).st_dev,
                          "lock_inode": os.fstat(lock).st_ino, "control_device": os.fstat(control).st_dev,
                          "control_inode": os.fstat(control).st_ino, "guard_device": guard_info.st_dev,
                          "guard_inode": guard_info.st_ino}
                if expected_contract_sha256 is not None and config["contract_sha256"] != expected_contract_sha256:
                    raise ValueError("Bootstrap target contract changed before controller start")
                try:
                    journal.publish_at(parent, "supervisor-config.json", config,
                                       guard=lambda name: runtime.guard(contract, [directory / name], inherited_policy=inherited_policy,
                                                                        expected_sha256=expected_contract_sha256))
                except FileExistsError:
                    existing, _ = journal.read_at(parent, "supervisor-config.json")
                    legacy = {key: item for key, item in config.items() if key not in {"guard_device", "guard_inode"}}
                    if existing not in (config, legacy):
                        raise ValueError("Supervisor configuration differs from the original run")
                    config = existing
                runtime.guard(contract, [directory / "supervisor-stderr"], inherited_policy=inherited_policy,
                              expected_sha256=expected_contract_sha256)
                log = lock_file(parent, "supervisor-stderr")
                try:
                    os.lseek(log, 0, os.SEEK_END)
                    process = subprocess.Popen([sys.executable, "-I", "-B", str(Path(__file__).resolve()),
                                                "--worker", str(lock)], stdin=subprocess.PIPE,
                                               stdout=subprocess.DEVNULL, stderr=log, start_new_session=True,
                                               pass_fds=(lock,))
                finally:
                    os.close(log)
                try:
                    payload = {"config": config, "inherited_policy": inherited_policy} if inherited_policy else config
                    process.stdin.write(json.dumps(payload).encode())
                    process.stdin.close()
                    threading.Thread(target=process.wait, daemon=True).start()
                except BaseException:
                    process.terminate()
                    process.wait()
                    raise
                if expected_contract_sha256 is not None:
                    try:
                        runtime.guard(contract, [], inherited_policy=inherited_policy,
                                      expected_sha256=expected_contract_sha256)
                    except (OSError, ValueError) as error:
                        return {"status": "uncertain", "pid": process.pid,
                                "reason": "Controller was launched but its contract binding needs reconciliation: " + str(error)}
                return {"status": "running", "pid": process.pid, "deadline_at": deadline.isoformat()}
            finally:
                os.close(lock)
        finally:
            if request is not None:
                os.close(request)
            os.close(control)


def stop(contract_path):
    """Request a graceful controller stop; active guarded operations continue."""
    contract = Path(contract_path)
    directory = paths(contract)
    with workflow.state.open_directory(directory, create=True) as parent:
        request = acquire_request_lock(parent)
        try:
            lock = lock_file(parent, "supervisor.lock")
            try:
                verify_controller_lock(parent, lock)
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    verify_controller_lock(parent, lock)
                    verify_request_lock(parent, request)
                    publish_stop(parent, directory, contract)
                    verify_request_lock(parent, request)
                    return {"status": "stopping"}
                guard_lock = lock_file(parent, "supervisor-guard.lock")
                try:
                    try:
                        fcntl.flock(guard_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        verify_guard_lock(parent, guard_lock)
                        verify_request_lock(parent, request)
                        publish_stop(parent, directory, contract)
                        verify_request_lock(parent, request)
                        return {"status": "stopping"}
                    verify_guard_lock(parent, guard_lock)
                finally:
                    os.close(guard_lock)
                return {"status": "not-running"}
            finally:
                os.close(lock)
        finally:
            os.close(request)


def control_in_progress(parent):
    """Observe a control request without waiting for it while holding request lock."""
    if not journal.exists_at(parent, "supervisor-control.lock"):
        return False
    control = lock_file(parent, "supervisor-control.lock")
    try:
        verify_control_lock(parent, control)
        try:
            fcntl.flock(control, fcntl.LOCK_SH | fcntl.LOCK_NB)
            busy = False
        except BlockingIOError:
            busy = True
        verify_control_lock(parent, control)
        return busy
    finally:
        os.close(control)


def status(contract_path, *, inherited_policy=()):
    """Report actual lock ownership and the last durable controller result."""
    contract = Path(contract_path)
    directory = paths(contract, inherited_policy=inherited_policy)
    opened = False
    try:
        parent_context = workflow.state.open_directory(directory)
        with parent_context as parent:
            opened = True
            request = acquire_request_lock(parent)
            try:
                try:
                    lock = os.open("supervisor.lock", os.O_RDWR | os.O_NOFOLLOW, dir_fd=parent)
                except FileNotFoundError:
                    if journal.exists_at(parent, "supervisor-config.json"):
                        raise ValueError("Supervisor lock is missing")
                    if control_in_progress(parent):
                        return {"status": "uncertain", "reason": "Supervisor control operation is in progress"}
                    return {"status": "not-started"}
                try:
                    verify_controller_lock(parent, lock)
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        running = False
                    except BlockingIOError:
                        running = True
                    guard_lock = lock_file(parent, "supervisor-guard.lock")
                    try:
                        verify_guard_lock(parent, guard_lock)
                        if not running:
                            try:
                                fcntl.flock(guard_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            except BlockingIOError:
                                running = True
                            verify_guard_lock(parent, guard_lock)
                    finally:
                        os.close(guard_lock)
                    record = None
                    if journal.exists_at(parent, "supervisor-status.json"):
                        record, _ = journal.read_at(parent, "supervisor-status.json")
                    control_busy = not running and control_in_progress(parent)
                    verify_request_lock(parent, request)
                    if running:
                        return {"status": "stopping" if journal.exists_at(parent, "supervisor-stop.json") else "running",
                                "last_result": record}
                    if control_busy:
                        return {"status": "uncertain", "reason": "Supervisor control operation is in progress",
                                "last_result": record}
                    if record and record.get("status") in {"blocked", "stopped", "completed"}:
                        return record
                    if record and record.get("reconciliation_required") is True:
                        return record
                    if record is None and not journal.exists_at(parent, "supervisor-config.json"):
                        return {"status": "not-started"}
                    return {"status": "interrupted", "last_result": record}
                finally:
                    os.close(lock)
            finally:
                os.close(request)
    except TimeoutError as error:
        if str(error) != "Supervisor request lock is busy":
            raise
        return {"status": "uncertain", "reason": "Supervisor control operation is in progress"}
    except FileNotFoundError:
        if opened:
            raise
        return {"status": "not-started"}


def worker(config, lock, *, inherited_policy=()):
    """Hold the inherited controller lock and reconcile steps until stopped."""
    contract = Path(config["contract_path"])
    directory = paths(contract, inherited_policy=inherited_policy, expected_sha256=config["contract_sha256"])
    with workflow.state.open_directory(directory) as parent:
        lock_stat = os.stat("supervisor.lock", dir_fd=parent, follow_symlinks=False)
        if not stat.S_ISREG(lock_stat.st_mode) or not os.path.samestat(lock_stat, os.fstat(lock)):
            raise ValueError("Supervisor lock binding changed")
        saved, _ = journal.read_at(parent, "supervisor-config.json")
        if saved != config or journal.file_sha256(contract) != config["contract_sha256"]:
            raise ValueError("Supervisor configuration or contract changed")
        previous = None
        if journal.exists_at(parent, "supervisor-status.json"):
            previous, _ = journal.read_at(parent, "supervisor-status.json")
            unresolved = journal.unresolved_attribution_status(previous)
            if unresolved is not None:
                previous = unresolved
            elif isinstance(previous, dict) and previous.get("status") == "stopped":
                previous = previous.get("last_result")
            else:
                interrupted = journal.unresolved_attribution_status(previous, include_running=True)
                if interrupted is not None:
                    previous = {**interrupted, "status": "uncertain", "reconciliation_required": True,
                                "next_action": "observe", "reason": "Interrupted attribution requires reconciliation"}
        pending = None
        if (isinstance(previous, dict) and previous.get("stage") == "slice-check-attribution"
                and (previous.get("status") in {"running", "uncertain"} or previous.get("observation_only") is True)):
            if (previous.get("status") == "running" and previous.get("reconciliation_required") is not True
                    and previous.get("deadline_at") is not None and not deadline_elapsed(previous["deadline_at"])
                    and attribution_observation_request(previous) is not None):
                pending = {**previous, "observation_only": True}
            else:
                if previous.get("status") == "running":
                    reason = (previous.get("reason", "Attribution requires reconciliation")
                              if previous.get("reconciliation_required") is True else
                              "Original autonomous deadline is unavailable, reached or invalid"
                              if previous.get("deadline_at") is None or deadline_elapsed(previous["deadline_at"])
                              else "Attribution operation identity requires reconciliation")
                    previous = {**previous, "status": "uncertain", "reconciliation_required": True,
                                "reason": reason, "next_action": "observe"}
                    if not isinstance(previous.get("observation"), dict):
                        previous["observation"] = {"status": "unavailable", "possibly_live": True}
                elif previous.get("status") == "uncertain":
                    previous = {**previous, "reconciliation_required": True}
                atomic_status(parent, directory, contract, previous, inherited_policy=inherited_policy,
                              expected_sha256=config["contract_sha256"])
                return
        while True:
            control = lock_file(parent, "supervisor-control.lock")
            try:
                verify_control_lock(parent, control)
                fcntl.flock(control, fcntl.LOCK_EX)
                verify_control_lock(parent, control)
                if journal.exists_at(parent, "supervisor-stop.json"):
                    stopped = {"status": "stopped", "reason": "Stop requested",
                               "at": datetime.now(timezone.utc).isoformat()}
                    if journal.exists_at(parent, "supervisor-status.json"):
                        try:
                            previous, _ = journal.read_at(parent, "supervisor-status.json")
                        except json.JSONDecodeError:
                            previous = None
                        if isinstance(previous, dict):
                            if previous.get("status") == "stopped" and isinstance(previous.get("last_result"), dict):
                                previous = previous["last_result"]
                            if isinstance(previous, dict):
                                stopped["last_result"] = previous
                    atomic_status(parent, directory, contract, stopped, inherited_policy=inherited_policy,
                                  expected_sha256=config["contract_sha256"])
                    return
                try:
                    dispatch_marker = [None]
                    if pending is None:
                        def before_attribution(repo, kind, identifier, failed, deadline_at, failed_observation=None):
                            marker = {"status": "uncertain", "stage": "slice-check-attribution", "repo": repo,
                                      "check_stage": kind, "phase_id": identifier, "failed_phase_id": failed,
                                      "deadline_at": deadline_at, "observation_only": True,
                                      "observation": {"status": "unavailable", "possibly_live": True},
                                      "reconciliation_required": True, "next_action": "observe",
                                      "reason": "Attribution dispatch was interrupted; evidence requires reconciliation",
                                      "at": datetime.now(timezone.utc).isoformat()}
                            if isinstance(failed_observation, dict):
                                marker["failed_check_observation"] = failed_observation
                            if attribution_observation_request(marker) is None or dispatch_marker[0] is not None:
                                raise ValueError("Invalid or repeated attribution dispatch binding")
                            dispatch_marker[0] = marker
                            atomic_status(parent, directory, contract, marker, inherited_policy=inherited_policy,
                                          expected_sha256=config["contract_sha256"])
                        result = schedule.step(config["project_root"], str(contract), config["host"], config["executable"],
                                               inherited_policy=inherited_policy,
                                               expected_contract_sha256=config["contract_sha256"],
                                               attribution_dispatch=before_attribution)
                        if dispatch_marker[0] is not None and (
                                not isinstance(result, dict) or result.get("stage") != "slice-check-attribution"
                                or result.get("phase_id") != dispatch_marker[0]["phase_id"]
                                or result.get("failed_phase_id") != dispatch_marker[0]["failed_phase_id"]):
                            returned = result if isinstance(result, dict) else {"status": "unavailable"}
                            result = {**dispatch_marker[0], "reason": "Attribution dispatch result requires reconciliation",
                                      "dispatch_observation": returned}
                            observation = returned.get("observation")
                            if isinstance(observation, dict):
                                operation = observation.get("operation") or returned.get("phase_id")
                                dependency = {**observation, "operation": operation}
                                result["dependency_observation"] = dependency
                                result["unresolved_operations"] = [{"operation": operation,
                                                                     "observation": dependency}]
                    else:
                        request = attribution_observation_request(pending)
                        try:
                            marker = {**pending, "status": "uncertain", "observation_only": True,
                                      "reconciliation_required": True, "next_action": "observe",
                                      "reason": "Attribution observation was interrupted; evidence requires reconciliation",
                                      "at": datetime.now(timezone.utc).isoformat()}
                            atomic_status(parent, directory, contract, marker, inherited_policy=inherited_policy,
                                          expected_sha256=config["contract_sha256"])
                            with workflow.state.controller_binding.scope(contract, inherited_policy, config["contract_sha256"]):
                                value = workflow.contract(str(contract), inherited_policy=inherited_policy,
                                                          expected_sha256=config["contract_sha256"])
                                if workflow.read_policy(value):
                                    raise ValueError("Attribution observer imports cannot yet be audited under read_excludes")
                                runtime.guard(contract, [Path(__file__).with_name("slice_failed_check_attribution.py")],
                                              inherited_policy=inherited_policy, expected_sha256=config["contract_sha256"])
                                attribution = load("slice_failed_check_attribution")
                                observed = attribution.advance(config["project_root"], str(contract), request["repo"],
                                    config["host"], config["executable"], kind=request["kind"], verify_models=False,
                                    observe_phase_id=request["phase_id"], failed_phase_id=request["failed_phase_id"])
                                expected_path = str(contract.parent / request["repo"] / "failed-check-attribution"
                                                    / (request["phase_id"] + ".json"))
                                if (not isinstance(observed, dict)
                                        or observed.get("status") not in {"running", "uncertain", "blocked", "attributed"}
                                        or observed.get("phase_id") != request["phase_id"]
                                        or observed.get("failed_phase_id") != request["failed_phase_id"]
                                        or (observed.get("status") == "attributed" and
                                            (observed.get("attribution_path") != expected_path
                                             or not isinstance(observed.get("attribution_sha256"), str)
                                             or re.fullmatch(r"[0-9a-f]{64}", observed["attribution_sha256"]) is None))):
                                    raise ValueError("Attribution observer returned a different operation or invalid result")
                                if observed["status"] == "attributed":
                                    if workflow.guarded_sha(expected_path, value) != observed["attribution_sha256"]:
                                        raise ValueError("Published attribution changed before controller continuation")
                                    observed = {**observed, "observation": attribution.require_current_attribution(
                                        contract, request["phase_id"])}
                        except Exception as error:
                            observed = {"status": "uncertain", "reason": "Attribution observation requires reconciliation: " + str(error),
                                        "observation": {"status": "unavailable", "possibly_live": True},
                                        "reconciliation_required": True, "next_action": "observe"}
                        observation = observed.get("observation")
                        if (isinstance(observation, dict) and isinstance(observation.get("operation"), str)
                                and observation["operation"] != request["phase_id"]):
                            observed = {**observed, "dependency_observation": observation,
                                        "observation": {"status": "unavailable", "possibly_live": True}}
                            observation = observed["observation"]
                        if ((not isinstance(observation, dict) or observation.get("status") == "unavailable")
                                and isinstance(pending.get("observation"), dict)):
                            observed = {**observed, "previous_observation": pending["observation"]}
                        if observed.get("status") == "uncertain":
                            observed = {**observed, "reconciliation_required": True}
                        result = {**pending, **observed, "observation_only": True}
                        if observed.get("status") == "attributed":
                            result = {**result, "status": "running", "observation_only": False,
                                      "reason": "Attribution confirmed; revalidating lifecycle",
                                      "reconciliation_required": False, "next_action": "observe"}
                            pending = None
                        elif result.get("status") == "running" and result.get("reconciliation_required") is not True:
                            pending = result
                    if result.get("stage") == "slice-check-attribution" and result.get("status") == "uncertain":
                        result = {**result, "reconciliation_required": True,
                                  "next_action": result.get("next_action") or "observe"}
                    if (pending is None and result.get("stage") == "slice-check-attribution"
                            and result.get("status") == "running"
                            and result.get("observation_only") is not False
                            and result.get("reconciliation_required") is not True):
                        if attribution_observation_request(result) is None:
                            result = {**result, "status": "uncertain", "reconciliation_required": True,
                                      "reason": "Attribution operation identity requires reconciliation",
                                      "next_action": "observe"}
                        else:
                            pending = {**result, "observation_only": True}
                            result = pending
                except BlockingIOError as error:
                    result = ({**dispatch_marker[0], "reason": "Attribution dispatch requires reconciliation: " + str(error)}
                              if dispatch_marker[0] is not None else
                              {"status": "uncertain", "reason": str(error), "next_action": "observe"})
                except Exception as error:
                    traceback.print_exc()
                    if dispatch_marker[0] is not None:
                        result = {**dispatch_marker[0], "reason": "Attribution dispatch requires reconciliation: " + str(error)}
                    elif (isinstance(error, FileNotFoundError) and error.filename == config["executable"]
                            and error.strerror == "Selected host executable is missing or not executable"):
                        result = {"status": "blocked", "stage": "agent-dispatch", "reason": error.strerror}
                        for attribute in ("phase_id", "repo", "phase"):
                            if getattr(error, attribute, None) is not None:
                                result["stage" if attribute == "phase" else attribute] = getattr(error, attribute)
                    else:
                        try:
                            recovery = load("controller_recovery")
                            result = recovery.record(contract, config["contract_sha256"], error,
                                                     workflow=workflow, journal=journal, runtime=runtime,
                                                     inherited_policy=inherited_policy)
                        except Exception as recovery_error:
                            traceback.print_exc()
                            result = {"status": "blocked", "reason": str(error),
                                      "recovery_error": str(recovery_error)}
            finally:
                os.close(control)
            if pending is not None and result.get("deadline_at") is None:
                result = {**result, "status": "uncertain", "reason": "Original autonomous deadline is unavailable",
                          "reconciliation_required": True, "next_action": "observe"}
                if not isinstance(result.get("observation"), dict):
                    result["observation"] = {"status": "unavailable", "possibly_live": True}
                pending = None
            expired = (result.get("stage") == "slice-check-attribution"
                       and deadline_elapsed(result.get("deadline_at")))
            if expired:
                result = {**result, "status": "uncertain",
                          "reason": "Original autonomous deadline reached or invalid; attribution requires reconciliation",
                          "reconciliation_required": True, "next_action": "observe"}
                if not isinstance(result.get("observation"), dict):
                    result["observation"] = {"status": "unavailable", "possibly_live": True}
            record = {key: result[key] for key in ("status", "repo", "slice_id", "stage", "lifecycle_status", "phase_id", "phase_status", "reason", "gate_path",
                                                    "deadline_at", "state_path", "review_path", "assessment_path", "matrix_path", "capsule_path", "applied_path", "certificate_path",
                                                    "evidence_paths", "checks", "gate_results", "repairable_failures", "precheck", "digest", "diagnostic_path", "diagnostic", "descriptor_path", "failure", "observation",
                                                    "technical_retries_used", "technical_retries_limit",
                                                    "scope_reconciliation_retries_used", "scope_reconciliation_retries_limit",
                                                    "preflight_recovery_retries_used", "preflight_recovery_retries_limit",
                                                    "recovery_retries_used", "recovery_retries_used_at_least", "recovery_retries_remaining", "recovery_retries_limit",
                                                    "controller_recovery_path", "controller_retries_used", "controller_retries_limit", "recovery_error",
                                                    "unregistered_paths", "criterion_ids", "pending_requirements",
                                                    "handoff_observations", "handoff_path", "handoff_sha256", "scenario_observation",
                                                    "check_id", "check_stage", "blocker", "dependency_observation", "failed_phase_status",
                                                    "failed_phase_id", "attribution_path", "attribution_sha256", "routing",
                                                    "reservation_path", "authorization_path", "authorization_sha256",
                                                    "preparation_path", "preview_path", "destination_path",
                                                    "indexes_path", "index_candidates", "unresolved_indexes",
                                                    "selection_path", "index_update_paths", "archive_status", "archive_path",
                                                    "publication_path", "reconciliation_required", "next_action",
                                                    "unresolved_operations", "observation_only", "failed_check_observation",
                                                    "previous_observation", "dispatch_observation")
                      if key in result}
            record["at"] = datetime.now(timezone.utc).isoformat()
            atomic_status(parent, directory, contract, record, inherited_policy=inherited_policy,
                          expected_sha256=config["contract_sha256"])
            if result["status"] in {"blocked", "completed"} or expired or result.get("reconciliation_required") is True:
                return
            if result["status"] in {"running", "uncertain"}:
                time.sleep(2 if pending is not None else .5)


def start_anchor(config, *, inherited_policy=()):
    contract = Path(config["contract_path"])
    anchor = Path(__file__).resolve().with_name("supervisor_anchor.py")
    runtime.guard(contract, [anchor, Path(sys.executable)], inherited_policy=inherited_policy,
                  expected_sha256=config["contract_sha256"])
    lifetime_read, lifetime_write = os.pipe()
    ready_read, ready_write = os.pipe()
    process = None
    try:
        process = subprocess.Popen([sys.executable, "-I", "-B", str(anchor), "anchor", str(lifetime_read), str(ready_write)],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=None,
                                   pass_fds=(lifetime_read, ready_write))
        os.close(lifetime_read)
        lifetime_read = None
        os.close(ready_write)
        ready_write = None
        ready, _, _ = select.select([ready_read], [], [], 10)
        if not ready or os.read(ready_read, 1) != b"1":
            raise OSError("Supervisor process-group anchor failed to start")
        os.set_blocking(lifetime_write, False)
        return lifetime_write, process
    except BaseException:
        os.close(lifetime_write)
        if process is not None:
            process.kill()
            process.wait()
        raise
    finally:
        for descriptor in (lifetime_read, ready_read, ready_write):
            if descriptor is not None:
                os.close(descriptor)


def start_deadline_guard(config, lock, anchor, anchor_lifetime, *, recovered_exit=None, controller_restart=None, inherited_policy=()):
    """Start a separate observer before executing any controller step."""
    contract = Path(config["contract_path"])
    directory = paths(contract, inherited_policy=inherited_policy, expected_sha256=config["contract_sha256"])
    deadline = journal.autonomous_deadline(str(contract), inherited_policy=inherited_policy,
                                           expected_contract_sha256=config["contract_sha256"])
    if deadline is None:
        raise ValueError("Detached supervisor requires a bound autonomous deadline")
    if datetime.now(timezone.utc) >= deadline:
        raise ValueError("Autonomous deadline reached")
    if os.getpgrp() != os.getpid():
        raise ValueError("Detached supervisor must own its process group")
    guard = Path(__file__).resolve().with_name("supervisor_guard.py")
    runtime.guard(contract, [guard, Path(sys.executable)], inherited_policy=inherited_policy,
                  expected_sha256=config["contract_sha256"])
    lifetime_read, lifetime_write = os.pipe()
    ready_read, ready_write = os.pipe()
    process = None
    try:
        with workflow.state.open_directory(directory) as parent:
            arguments = {"parent": os.getpid(), "group": os.getpgrp(), "directory_fd": parent, "lock_fd": lock,
                         "lifetime_fd": lifetime_read, "ready_fd": ready_write, "contract": str(contract),
                         "contract_sha256": config["contract_sha256"],
                         "deadline_at": deadline.isoformat(), "started_at": datetime.now(timezone.utc).isoformat(),
                         "anchor": anchor, "anchor_fd": anchor_lifetime}
            if inherited_policy:
                arguments["inherited_policy"] = inherited_policy
            if recovered_exit is not None:
                arguments["recovered_exit"] = recovered_exit
            if controller_restart is not None:
                arguments["controller_restart"] = controller_restart
            process = subprocess.Popen([sys.executable, "-I", "-B", str(guard), "guard"], stdin=subprocess.PIPE,
                                       stdout=subprocess.DEVNULL, stderr=None, start_new_session=True,
                                       pass_fds=(parent, lock, lifetime_read, ready_write, anchor_lifetime))
            process.stdin.write(json.dumps(arguments).encode())
            process.stdin.close()
        os.close(lifetime_read)
        lifetime_read = None
        os.close(ready_write)
        ready_write = None
        wait = max(0, min(60, (deadline - datetime.now(timezone.utc)).total_seconds()))
        ready, _, _ = select.select([ready_read], [], [], wait)
        if not ready or os.read(ready_read, 1) != b"1":
            raise OSError("Supervisor deadline guard failed to start")
        return lifetime_write, process
    except BaseException:
        os.close(lifetime_write)
        if process is not None:
            process.terminate()
            process.wait()
        raise
    finally:
        for descriptor in (lifetime_read, ready_read, ready_write):
            if descriptor is not None:
                os.close(descriptor)


def start_emergency_guard(config, lock, started_at, anchor, anchor_lifetime, *, reason="Supervisor deadline guard recovery failed", inherited_policy=()):
    """Retain the run lock while stopping the controller if the normal guard cannot restart."""
    contract = Path(config["contract_path"])
    directory = paths(contract, inherited_policy=inherited_policy, expected_sha256=config["contract_sha256"])
    guard = Path(__file__).resolve().with_name("supervisor_emergency_guard.py")
    runtime.guard(contract, [guard, Path(sys.executable)], inherited_policy=inherited_policy,
                  expected_sha256=config["contract_sha256"])
    ready_read, ready_write = os.pipe()
    process = None
    try:
        with workflow.state.open_directory(directory) as parent:
            args = {"parent": os.getpid(), "group": os.getpgrp(), "directory_fd": parent, "lock_fd": lock,
                    "ready_fd": ready_write, "contract": str(contract), "started_at": started_at,
                    "contract_sha256": config["contract_sha256"],
                    "anchor": anchor, "anchor_fd": anchor_lifetime, "reason": reason}
            if inherited_policy:
                args["inherited_policy"] = inherited_policy
            process = subprocess.Popen([sys.executable, "-I", "-B", str(guard), "guard"], stdin=subprocess.PIPE,
                                       stdout=subprocess.DEVNULL, stderr=None, start_new_session=True,
                                       pass_fds=(parent, lock, ready_write, anchor_lifetime))
            process.stdin.write(json.dumps(args).encode())
            process.stdin.close()
        os.close(ready_write)
        ready_write = None
        ready, _, _ = select.select([ready_read], [], [], 10)
        if not ready or os.read(ready_read, 1) != b"1":
            raise OSError("Emergency supervisor guard failed to start")
        return process
    except BaseException:
        if process is not None:
            process.terminate()
            process.wait()
        raise
    finally:
        os.close(ready_read)
        if ready_write is not None:
            os.close(ready_write)


class GuardMonitor:
    """Restart an unexpectedly exited guard within a durable run-wide budget."""

    def __init__(self, config, lock, *, restart=None, inherited_policy=()):
        self.config, self.lock = config, lock
        self.inherited_policy = inherited_policy
        self.mutex = threading.Lock()
        self.closing = False
        self.closing_at = None
        self.forced = False
        self.started_at = datetime.now(timezone.utc).isoformat()
        self.directory = paths(Path(config["contract_path"]), inherited_policy=inherited_policy,
                               expected_sha256=config["contract_sha256"])
        self.deadline = journal.autonomous_deadline(config["contract_path"], inherited_policy=inherited_policy,
                                                    expected_contract_sha256=config["contract_sha256"])
        history = load("supervisor_guard_recovery").inspect(config["contract_path"], config["contract_sha256"],
                    workflow=workflow, journal=journal, runtime=runtime, inherited_policy=inherited_policy)
        if history["attempts"] > history["limit"]:
            raise ValueError("Supervisor deadline guard retries exhausted")
        self.anchor_lifetime, self.anchor = start_anchor(config, inherited_policy=inherited_policy)
        try:
            self.lifetime, self.guard = start_deadline_guard(config, lock, self.anchor.pid, self.anchor_lifetime,
                                                              controller_restart=restart, inherited_policy=inherited_policy)
        except BaseException:
            os.close(self.anchor_lifetime)
            self.anchor.wait()
            raise
        self.thread = threading.Thread(target=self.monitor, daemon=True)
        self.thread.start()

    def monitor(self):
        stop_at = None
        while True:
            try:
                code = self.guard.wait(timeout=.2)
            except subprocess.TimeoutExpired:
                with self.mutex:
                    if self.closing:
                        if self.closing_at is not None and time.monotonic() - self.closing_at >= 2:
                            self.guard.kill()
                        continue
                    try:
                        with workflow.state.open_directory(self.directory) as parent:
                            stopping = journal.exists_at(parent, "supervisor-stop.json")
                    except (OSError, ValueError):
                        stopping = False
                    if stopping and stop_at is None:
                        stop_at = time.monotonic()
                    elif not stopping:
                        stop_at = None
                    expired = self.deadline is not None and datetime.now(timezone.utc) >= self.deadline + timedelta(seconds=2)
                    if expired or stop_at is not None and time.monotonic() - stop_at >= 2:
                        self.guard.kill()
                        self.guard.wait()
                        os.close(self.lifetime)
                        self.lifetime = None
                        self.forced = True
                        reason = "Autonomous deadline reached" if expired else "Stop requested"
                        try:
                            start_emergency_guard(self.config, self.lock, self.started_at, self.anchor.pid,
                                                  self.anchor_lifetime, reason=reason, inherited_policy=self.inherited_policy)
                        except Exception:
                            traceback.print_exc()
                        return
                continue
            with self.mutex:
                if self.closing:
                    return
                os.close(self.lifetime)
                self.lifetime = None
                try:
                    self.lifetime, self.guard = start_deadline_guard(self.config, self.lock, self.anchor.pid,
                                                                      self.anchor_lifetime, recovered_exit=code,
                                                                      inherited_policy=self.inherited_policy)
                except Exception as error:
                    traceback.print_exc()
                    self.forced = True
                    if self.lifetime is not None:
                        try:
                            os.write(self.lifetime, b"E")
                            return
                        except (BrokenPipeError, OSError):
                            self.guard.wait()
                    try:
                        reason = "Autonomous deadline reached" if str(error) == "Autonomous deadline reached" else "Supervisor deadline guard recovery failed"
                        start_emergency_guard(self.config, self.lock, self.started_at, self.anchor.pid, self.anchor_lifetime,
                                              reason=reason, inherited_policy=self.inherited_policy)
                    except Exception:
                        traceback.print_exc()
                    return

    def close(self, completed):
        with self.mutex:
            self.closing = True
            self.closing_at = time.monotonic()
            if self.lifetime is not None and completed and not self.forced:
                try:
                    os.write(self.lifetime, b"D")
                except BrokenPipeError:
                    pass
            if self.lifetime is not None:
                os.close(self.lifetime)
        self.thread.join()
        os.close(self.anchor_lifetime)
        self.anchor.wait()


def reconcile_controller_restart(config, reference, *, inherited_policy=()):
    """Record an observed controller exit before re-entering the scheduler."""
    if not isinstance(reference, dict) or set(reference) != {"path", "sha256"}:
        raise ValueError("Invalid controller restart reference")
    contract = Path(config["contract_path"])
    path = Path(reference["path"])
    if path.parent != paths(contract, inherited_policy=inherited_policy, expected_sha256=config["contract_sha256"]) or not re.fullmatch(r"supervisor-restart-[0-9a-f]{32}\.json", path.name):
        raise ValueError("Controller restart reference is outside its run")
    decision = path.with_name(path.stem + "-decision.json")
    runtime.guard(contract, [decision], inherited_policy=inherited_policy, expected_sha256=config["contract_sha256"])
    saved, _ = journal.read(decision)
    if (not isinstance(saved, dict) or set(saved) != {"schema_version", "restart_sha256", "result"}
            or saved.get("schema_version") != 1 or saved.get("restart_sha256") != reference["sha256"]
            or not isinstance(saved.get("result"), dict)):
        raise ValueError("Controller restart decision changed")
    result = saved["result"]
    if result.get("status") == "blocked" and result.get("reason") == "Controller restart recovery failed":
        return result
    recovery = load("controller_recovery")
    result = recovery.record_restart(config, reference, os.getpid(), workflow=workflow, journal=journal, runtime=runtime,
                                     inherited_policy=inherited_policy)
    if saved != {"schema_version": 1, "restart_sha256": reference["sha256"], "result": result}:
        raise ValueError("Controller restart decision changed")
    return result


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "--worker":
        raise SystemExit("Supervisor worker is internal")
    payload, lock = json.load(sys.stdin), int(sys.argv[2])
    if isinstance(payload, dict) and set(payload) in ({"config", "restart"}, {"config", "inherited_policy"},
                                                       {"config", "restart", "inherited_policy"}):
        config, restart = payload["config"], payload.get("restart")
        inherited_policy = runtime.normalize_policy(payload.get("inherited_policy", ()))
    else:
        config, restart = payload, None
        inherited_policy = ()
    try:
        monitor = GuardMonitor(config, lock, restart=restart, inherited_policy=inherited_policy)
    except Exception as error:
        try:
            contract = Path(config["contract_path"])
            directory = paths(contract, inherited_policy=inherited_policy, expected_sha256=config["contract_sha256"])
            with workflow.state.open_directory(directory) as parent:
                reason = "Autonomous deadline reached" if str(error) == "Autonomous deadline reached" else "Supervisor deadline guard failed to start: " + str(error)
                blocked = retain_unresolved_attribution(parent, {"status": "blocked", "reason": reason,
                    "at": datetime.now(timezone.utc).isoformat()})
                atomic_status(parent, directory, contract, blocked, inherited_policy=inherited_policy,
                    expected_sha256=config["contract_sha256"])
        except Exception:
            traceback.print_exc()
        raise
    completed = False
    try:
        try:
            result = reconcile_controller_restart(config, restart, inherited_policy=inherited_policy) if restart is not None else None
        except Exception as error:
            traceback.print_exc()
            result = {"status": "blocked", "reason": "Controller restart recovery failed", "recovery_error": str(error)}
        if result is not None:
            contract = Path(config["contract_path"])
            directory = paths(contract, inherited_policy=inherited_policy, expected_sha256=config["contract_sha256"])
            with workflow.state.open_directory(directory) as parent:
                recorded = retain_unresolved_attribution(parent, {**result, "at": datetime.now(timezone.utc).isoformat()})
                atomic_status(parent, directory, contract, recorded,
                              inherited_policy=inherited_policy, expected_sha256=config["contract_sha256"])
        if result is None or result["status"] != "blocked":
            worker(config, lock, inherited_policy=inherited_policy)
        completed = True
    finally:
        monitor.close(completed)
