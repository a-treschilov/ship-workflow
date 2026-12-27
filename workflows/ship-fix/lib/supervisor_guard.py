"""Bound a detached controller's own process group by its authorized deadline."""

from datetime import datetime, timezone
import importlib.util
import fcntl
import json
import os
from pathlib import Path
import secrets
import select
import signal
import stat
import subprocess
import sys
import time
import traceback


def load(name):
    spec = importlib.util.spec_from_file_location("ship_supervisor_guard_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


journal = load("operation_journal")
runtime = load("runtime_access")


def atomic_status(directory, directory_path, contract, record, *, inherited_policy=(), expected_sha256=None):
    name = ".supervisor-guard-" + secrets.token_hex(16) + ".tmp"
    runtime.guard(contract, [directory_path / name, directory_path / "supervisor-status.json"],
                  inherited_policy=inherited_policy, expected_sha256=expected_sha256)
    if record.get("status") in {"stopped", "blocked"} and journal.exists_at(directory, "supervisor-status.json"):
        try:
            previous, _ = journal.read_at(directory, "supervisor-status.json")
        except (OSError, ValueError, TypeError):
            previous = None
        if isinstance(previous, dict):
            if previous.get("status") in {"stopped", "blocked"} and isinstance(previous.get("last_result"), dict):
                previous = previous["last_result"]
            if isinstance(previous, dict):
                record = {**record, "last_result": previous}
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(record, handle, sort_keys=True)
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


def group_alive(group):
    try:
        os.killpg(group, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def anchor_alive(descriptor):
    try:
        os.write(descriptor, b".")
        return True
    except BlockingIOError:
        return True
    except BrokenPipeError:
        return False


def unresolved_attributions(directory, operations, contract, config, *, inherited_policy=()):
    """Refuse a guard restart when an attribution operation cannot be confirmed finished."""
    return journal.unresolved_attribution_operations(directory, operations, contract, config, runtime=runtime,
                                                     inherited_policy=inherited_policy)


def block_interrupted_terminal(directory, operations, contract, config, previous, *, inherited_policy=(), deadline=None):
    marker = journal.unresolved_attribution_status(previous, include_running=True)
    if marker is not None:
        observation = marker.get("observation")
        observation = ({**observation, "possibly_live": True} if isinstance(observation, dict)
                       else {"status": "unavailable", "possibly_live": True})
        unresolved = [{"operation": marker.get("phase_id"),
                       "observation": observation}]
    else:
        unresolved = unresolved_attributions(directory, operations, contract, config, inherited_policy=inherited_policy)
    if not unresolved:
        return False
    record = {"status": "blocked", "reason": "Attribution requires reconciliation after controller interruption",
              "reconciliation_required": True, "next_action": "observe", "unresolved_operations": unresolved,
              "at": datetime.now(timezone.utc).isoformat()}
    if deadline is not None:
        record["deadline_at"] = deadline.isoformat()
    atomic_status(directory, operations, contract, record, inherited_policy=inherited_policy,
        expected_sha256=config["contract_sha256"])
    return True


def block_unreadable_status(directory, operations, contract, config, error, *, inherited_policy=(), deadline=None):
    unresolved = unresolved_attributions(directory, operations, contract, config, inherited_policy=inherited_policy)
    record = {"status": "blocked", "reason": "Controller status requires reconciliation: " + str(error),
              "reconciliation_required": True, "next_action": "observe" if unresolved else "inspect-evidence",
              "at": datetime.now(timezone.utc).isoformat()}
    if unresolved:
        record["unresolved_operations"] = unresolved
    if deadline is not None:
        record["deadline_at"] = deadline.isoformat()
    atomic_status(directory, operations, contract, record, inherited_policy=inherited_policy,
                  expected_sha256=config["contract_sha256"])


def restart_controller(directory, operations, contract, lock, guard_lock, config, old_pid, deadline, *, inherited_policy=()):
    """Hand the retained run lock to a new controller after an unexpected exit."""
    if journal.exists_at(directory, "supervisor-stop.json"):
        atomic_status(directory, operations, contract, {"status": "stopped", "reason": "Stop requested",
            "at": datetime.now(timezone.utc).isoformat()}, inherited_policy=inherited_policy,
            expected_sha256=config["contract_sha256"])
        return
    if datetime.now(timezone.utc) >= deadline:
        atomic_status(directory, operations, contract, {"status": "blocked", "reason": "Autonomous deadline reached",
            "deadline_at": deadline.isoformat(), "at": datetime.now(timezone.utc).isoformat()},
            inherited_policy=inherited_policy, expected_sha256=config["contract_sha256"])
        return
    runtime.guard(contract, [operations / "supervisor-status.json"], inherited_policy=inherited_policy,
                  expected_sha256=config["contract_sha256"])
    if journal.exists_at(directory, "supervisor-status.json"):
        try:
            previous, _ = journal.read_at(directory, "supervisor-status.json")
        except (OSError, ValueError, TypeError) as error:
            block_unreadable_status(directory, operations, contract, config, error, inherited_policy=inherited_policy,
                                    deadline=deadline)
            return
        if journal.unresolved_attribution_status(previous, include_running=True) is not None:
            atomic_status(directory, operations, contract,
                {"status": "blocked", "reason": "Interrupted attribution requires reconciliation",
                 "reconciliation_required": True, "next_action": "observe", "deadline_at": deadline.isoformat(),
                 "at": datetime.now(timezone.utc).isoformat()},
                inherited_policy=inherited_policy, expected_sha256=config["contract_sha256"])
            return
    unresolved = unresolved_attributions(directory, operations, contract, config, inherited_policy=inherited_policy)
    if unresolved:
        atomic_status(directory, operations, contract,
            {"status": "blocked", "reason": "Attribution operation requires reconciliation before controller restart",
             "reconciliation_required": True, "next_action": "observe", "unresolved_operations": unresolved,
             "deadline_at": deadline.isoformat(), "at": datetime.now(timezone.utc).isoformat()}, inherited_policy=inherited_policy,
            expected_sha256=config["contract_sha256"])
        return
    token = secrets.token_hex(16)
    name = "supervisor-restart-" + token + ".json"
    runtime.guard(contract, [operations / name], inherited_policy=inherited_policy, expected_sha256=config["contract_sha256"])
    marker = {"schema_version": 1, "run_id": config["run_id"] if "run_id" in config else contract.parent.name,
              "contract_sha256": config["contract_sha256"], "old_pid": old_pid,
              "at": datetime.now(timezone.utc).isoformat()}
    journal.publish_at(directory, name, marker, guard=lambda item: runtime.guard(contract, [operations / item],
                       inherited_policy=inherited_policy, expected_sha256=config["contract_sha256"]))
    _, digest = journal.read_at(directory, name)
    supervisor = Path(__file__).resolve().with_name("autonomous_supervisor.py")
    runtime.guard(contract, [supervisor, Path(sys.executable)], inherited_policy=inherited_policy,
                  expected_sha256=config["contract_sha256"])
    os.close(guard_lock)
    process = subprocess.Popen([sys.executable, "-I", "-B", str(supervisor), "--worker", str(lock)],
                               stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=None,
                               start_new_session=True, pass_fds=(lock,))
    try:
        payload = {"config": config, "restart": {"path": str(operations / name), "sha256": digest}}
        if inherited_policy:
            payload["inherited_policy"] = inherited_policy
        process.stdin.write(json.dumps(payload).encode())
        process.stdin.close()
    except BaseException:
        process.terminate()
        process.wait()
        raise


def run(arguments):
    """Retain the supervisor lock until the controller process group exits."""
    parent, group = arguments["parent"], arguments["group"]
    directory, lock, lifetime, ready = (arguments[key] for key in ("directory_fd", "lock_fd", "lifetime_fd", "ready_fd"))
    anchor, anchor_fd = arguments["anchor"], arguments["anchor_fd"]
    contract = Path(arguments["contract"])
    inherited_policy = runtime.normalize_policy(arguments.get("inherited_policy", ()))
    expected_hash = arguments.get("contract_sha256")
    if inherited_policy and expected_hash is None:
        raise ValueError("Inherited guard policy requires a bound contract hash")
    if (type(parent) is not int or parent <= 1 or group != parent or os.getppid() != parent
            or os.getpgid(parent) != group or os.getpgrp() == group):
        raise ValueError("Invalid supervisor process group")
    if (type(anchor) is not int or anchor <= 1 or os.getpgid(anchor) != group
            or not stat.S_ISFIFO(os.fstat(anchor_fd).st_mode)):
        raise ValueError("Invalid supervisor process-group anchor")
    operations = contract.parent / "operations"
    runtime.guard(contract, [contract, operations, operations / "supervisor-config.json", operations / "supervisor.lock",
                             operations / "supervisor-guard.lock", operations / "supervisor-guard-binding.json",
                             operations / "supervisor-stop.json"], inherited_policy=inherited_policy,
                  expected_sha256=expected_hash)
    with journal.open_directory(operations) as current:
        if not os.path.samestat(os.fstat(current), os.fstat(directory)):
            raise ValueError("Supervisor directory changed")
    info = os.fstat(lock)
    named = os.stat("supervisor.lock", dir_fd=directory, follow_symlinks=False)
    config, _ = journal.read_at(directory, "supervisor-config.json")
    if (not stat.S_ISREG(named.st_mode) or not os.path.samestat(info, named) or not isinstance(config, dict)
            or config.get("lock_device") != info.st_dev or config.get("lock_inode") != info.st_ino
            or config.get("contract_path") != str(contract)
            or (expected_hash is not None and config.get("contract_sha256") != expected_hash)
            or config.get("contract_sha256") != journal.file_sha256(contract)):
        raise ValueError("Supervisor lock or configuration changed")
    guard_lock = journal.descriptor_paths.open_shared_file("supervisor-guard.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                                                            0o600, dir_fd=directory)
    guard_info = os.fstat(guard_lock)
    guard_named = os.stat("supervisor-guard.lock", dir_fd=directory, follow_symlinks=False)
    if (not stat.S_ISREG(guard_named.st_mode) or not os.path.samestat(guard_info, guard_named)
            or guard_info.st_uid != os.getuid() or guard_info.st_nlink != 1 or stat.S_IMODE(guard_info.st_mode) & 0o077):
        raise ValueError("Invalid supervisor guard lock")
    fcntl.flock(guard_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    if not os.path.samestat(os.fstat(guard_lock), os.stat("supervisor-guard.lock", dir_fd=directory, follow_symlinks=False)):
        raise ValueError("Supervisor guard lock was replaced")
    binding, _ = journal.read_at(directory, "supervisor-guard-binding.json")
    if binding != {"schema_version": 1, "device": guard_info.st_dev, "inode": guard_info.st_ino}:
        raise ValueError("Supervisor guard lock binding changed")
    if ("guard_device" in config or "guard_inode" in config) and (
            config.get("guard_device") != guard_info.st_dev or config.get("guard_inode") != guard_info.st_ino):
        raise ValueError("Supervisor guard configuration changed")
    deadline = journal.autonomous_deadline(str(contract), inherited_policy=inherited_policy,
                                           expected_contract_sha256=config["contract_sha256"])
    if deadline is None or deadline.isoformat() != arguments["deadline_at"]:
        raise ValueError("Supervisor deadline binding changed")
    if "controller_restart" in arguments:
        reference = arguments["controller_restart"]
        workflow_path = Path(__file__).resolve().parent.parent / "scripts/ship_workflow.py"
        runtime.guard(contract, [Path(__file__).resolve().with_name("controller_recovery.py"), workflow_path],
                      inherited_policy=inherited_policy, expected_sha256=config["contract_sha256"])
        spec = importlib.util.spec_from_file_location("ship_guard_controller_recovery_workflow", workflow_path)
        workflow = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(workflow)
        recovery = load("controller_recovery")
        try:
            result = recovery.record_restart(config, reference, parent, workflow=workflow, journal=journal, runtime=runtime,
                                             inherited_policy=inherited_policy)
        except Exception as error:
            traceback.print_exc()
            result = {"status": "blocked", "reason": "Controller restart recovery failed", "recovery_error": str(error)}
        path = Path(reference["path"])
        decision = path.with_name(path.stem + "-decision.json")
        runtime.guard(contract, [decision], inherited_policy=inherited_policy, expected_sha256=config["contract_sha256"])
        expected = {"schema_version": 1, "restart_sha256": reference["sha256"], "result": result}
        try:
            journal.publish_at(directory, decision.name, expected, guard=lambda item: runtime.guard(contract, [operations / item],
                               inherited_policy=inherited_policy, expected_sha256=config["contract_sha256"]))
        except FileExistsError:
            saved, _ = journal.read_at(directory, decision.name)
            if saved != expected:
                raise ValueError("Controller restart decision changed")
    recovery_reason = None
    if "recovered_exit" in arguments:
        try:
            workflow_path = Path(__file__).resolve().parent.parent / "scripts/ship_workflow.py"
            runtime.guard(contract, [Path(__file__).resolve().with_name("supervisor_guard_recovery.py"), workflow_path],
                          inherited_policy=inherited_policy, expected_sha256=config["contract_sha256"])
            recovery = load("supervisor_guard_recovery")
            spec = importlib.util.spec_from_file_location("ship_guard_recovery_workflow", workflow_path)
            workflow = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(workflow)
            decision = recovery.record(contract, config["contract_sha256"], arguments["recovered_exit"],
                                       workflow=workflow, journal=journal, runtime=runtime,
                                       inherited_policy=inherited_policy)
            if decision["status"] == "blocked":
                recovery_reason = "Supervisor deadline guard retries exhausted"
        except Exception:
            traceback.print_exc()
            recovery_reason = "Supervisor deadline guard recovery failed"
    os.write(ready, b"1")
    os.close(ready)
    reason = recovery_reason
    try:
        while reason is None:
            remaining = (deadline - datetime.now(timezone.utc)).total_seconds()
            if remaining <= 0:
                reason = "Autonomous deadline reached"
                break
            if not anchor_alive(anchor_fd):
                reason = "Supervisor process-group anchor failed"
                break
            if journal.exists_at(directory, "supervisor-stop.json"):
                reason = "Stop requested"
                break
            readable, _, _ = select.select([lifetime], [], [], min(remaining, .1))
            if readable:
                message = os.read(lifetime, 1)
                if message == b"D":
                    os.close(lifetime)
                    return
                if message == b"F":
                    reason = "Supervisor deadline guard retries exhausted"
                    break
                if message == b"E":
                    reason = "Supervisor deadline guard recovery failed"
                    break
                if not message:
                    reason = "Controller interrupted"
                    break
    except (OSError, ValueError):
        reason = "Supervisor deadline guard failed"
    os.close(lifetime)
    if reason is not None:
        try:
            os.killpg(group, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        until = time.monotonic() + 5
        while group_alive(group) and time.monotonic() < until:
            time.sleep(.05)
        if group_alive(group) and anchor_alive(anchor_fd):
            try:
                os.killpg(group, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        while group_alive(group):
            time.sleep(.05)
        status_error = None
        try:
            runtime.guard(contract, [operations / "supervisor-status.json"], inherited_policy=inherited_policy,
                          expected_sha256=config["contract_sha256"])
            previous = journal.read_at(directory, "supervisor-status.json")[0] if journal.exists_at(directory, "supervisor-status.json") else None
        except (OSError, ValueError, TypeError) as error:
            previous = None
            status_error = error
        if status_error is not None:
            block_unreadable_status(directory, operations, contract, config, status_error, inherited_policy=inherited_policy,
                                    deadline=deadline)
            return
        if block_interrupted_terminal(directory, operations, contract, config, previous, inherited_policy=inherited_policy,
                                      deadline=deadline):
            return
        started = datetime.fromisoformat(arguments["started_at"].replace("Z", "+00:00"))
        terminal = False
        if (isinstance(previous, dict) and previous.get("status") in {"completed", "blocked", "stopped"}
                and isinstance(previous.get("at"), str)):
            try:
                at = datetime.fromisoformat(previous["at"].replace("Z", "+00:00"))
                terminal = at.tzinfo is not None and at.utcoffset() is not None and at >= started
            except ValueError:
                terminal = False
        if not terminal and reason == "Controller interrupted":
            try:
                restart_controller(directory, operations, contract, lock, guard_lock, config, parent, deadline,
                                   inherited_policy=inherited_policy)
            except Exception as error:
                traceback.print_exc()
                atomic_status(directory, operations, contract, {"status": "blocked", "reason": "Controller restart failed: " + str(error),
                    "at": datetime.now(timezone.utc).isoformat()}, inherited_policy=inherited_policy,
                    expected_sha256=config["contract_sha256"])
        elif not terminal:
            record = {"status": "stopped" if reason == "Stop requested" else "blocked", "reason": reason,
                      "at": datetime.now(timezone.utc).isoformat()}
            if reason == "Autonomous deadline reached":
                record["deadline_at"] = deadline.isoformat()
            atomic_status(directory, operations, contract, record, inherited_policy=inherited_policy,
                          expected_sha256=config["contract_sha256"])


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] != "guard":
        raise SystemExit("Invalid supervisor guard action")
    run(json.load(sys.stdin))
