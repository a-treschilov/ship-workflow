"""Stop a controller safely when its ordinary deadline guard cannot be restarted."""

from datetime import datetime, timezone
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import signal
import stat
import sys
import time


spec = importlib.util.spec_from_file_location("ship_emergency_guard_journal", Path(__file__).with_name("operation_journal.py"))
journal = importlib.util.module_from_spec(spec)
spec.loader.exec_module(journal)
spec = importlib.util.spec_from_file_location("ship_emergency_guard_runtime", Path(__file__).with_name("runtime_access.py"))
runtime = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runtime)


def alive(group):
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


def run(args):
    parent, group = args["parent"], args["group"]
    directory, lock, ready = args["directory_fd"], args["lock_fd"], args["ready_fd"]
    anchor, anchor_fd = args["anchor"], args["anchor_fd"]
    contract = Path(args["contract"])
    inherited_policy = runtime.normalize_policy(args.get("inherited_policy", ()))
    expected_hash = args.get("contract_sha256")
    if inherited_policy and expected_hash is None:
        raise ValueError("Inherited guard policy requires a bound contract hash")
    reason = args.get("reason")
    if reason not in {"Supervisor deadline guard recovery failed", "Autonomous deadline reached", "Stop requested"}:
        raise ValueError("Invalid emergency guard reason")
    if (type(parent) is not int or parent <= 1 or group != parent or os.getppid() != parent
            or os.getpgid(parent) != group or os.getpgrp() == group):
        raise ValueError("Invalid emergency supervisor process group")
    if (type(anchor) is not int or anchor <= 1 or os.getpgid(anchor) != group
            or not stat.S_ISFIFO(os.fstat(anchor_fd).st_mode)):
        raise ValueError("Invalid emergency supervisor anchor")
    operations = contract.parent / "operations"
    runtime.guard(contract, [contract, operations, operations / "supervisor.lock", operations / "supervisor-guard.lock",
                             operations / "supervisor-guard-binding.json", operations / "supervisor-config.json",
                             operations / "supervisor-stop.json"], inherited_policy=inherited_policy,
                  expected_sha256=expected_hash)
    with journal.open_directory(operations) as current:
        if not os.path.samestat(os.fstat(current), os.fstat(directory)):
            raise ValueError("Emergency supervisor directory changed")
    info = os.fstat(lock)
    named = os.stat("supervisor.lock", dir_fd=directory, follow_symlinks=False)
    config, _ = journal.read_at(directory, "supervisor-config.json")
    if (not stat.S_ISREG(named.st_mode) or not os.path.samestat(info, named) or not isinstance(config, dict)
            or config.get("lock_device") != info.st_dev or config.get("lock_inode") != info.st_ino
            or (expected_hash is not None and config.get("contract_sha256") != expected_hash)
            or config.get("contract_path") != str(contract) or config.get("contract_sha256") != journal.file_sha256(contract)):
        raise ValueError("Emergency supervisor binding changed")
    deadline = None
    if reason == "Autonomous deadline reached":
        deadline = journal.autonomous_deadline(str(contract), inherited_policy=inherited_policy,
                                               expected_contract_sha256=config["contract_sha256"])
        if deadline is None or datetime.now(timezone.utc) < deadline:
            raise ValueError("Emergency deadline is not reached")
    if reason == "Stop requested" and not journal.exists_at(directory, "supervisor-stop.json"):
        raise ValueError("Emergency stop request is missing")
    guard_lock = journal.descriptor_paths.open_shared_file("supervisor-guard.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                                                            0o600, dir_fd=directory)
    guard_info = os.fstat(guard_lock)
    guard_named = os.stat("supervisor-guard.lock", dir_fd=directory, follow_symlinks=False)
    binding, _ = journal.read_at(directory, "supervisor-guard-binding.json")
    if (not stat.S_ISREG(guard_named.st_mode) or not os.path.samestat(guard_info, guard_named)
            or binding != {"schema_version": 1, "device": guard_info.st_dev, "inode": guard_info.st_ino}):
        raise ValueError("Emergency guard lock binding changed")
    fcntl.flock(guard_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    os.write(ready, b"1")
    os.close(ready)
    try:
        os.killpg(group, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass
    until = time.monotonic() + 5
    while alive(group) and time.monotonic() < until:
        time.sleep(.05)
    if alive(group) and anchor_alive(anchor_fd):
        try:
            os.killpg(group, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    while alive(group):
        time.sleep(.05)
    try:
        previous = journal.read_at(directory, "supervisor-status.json")[0] if journal.exists_at(directory, "supervisor-status.json") else None
    except json.JSONDecodeError:
        previous = None
    started = datetime.fromisoformat(args["started_at"].replace("Z", "+00:00"))
    if (isinstance(previous, dict) and previous.get("status") in {"completed", "blocked", "stopped"}
            and isinstance(previous.get("at"), str)):
        try:
            at = datetime.fromisoformat(previous["at"].replace("Z", "+00:00"))
            if at.tzinfo is not None and at.utcoffset() is not None and at >= started:
                return
        except ValueError:
            pass
    name = ".supervisor-emergency-" + os.urandom(16).hex() + ".tmp"
    runtime.guard(contract, [operations / name, operations / "supervisor-status.json"],
                  inherited_policy=inherited_policy, expected_sha256=config["contract_sha256"])
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            record = {"status": "stopped" if reason == "Stop requested" else "blocked", "reason": reason,
                      "at": datetime.now(timezone.utc).isoformat()}
            if isinstance(previous, dict):
                if previous.get("status") in {"stopped", "blocked"} and isinstance(previous.get("last_result"), dict):
                    previous = previous["last_result"]
                if isinstance(previous, dict):
                    record["last_result"] = previous
            if deadline is not None:
                record["deadline_at"] = deadline.isoformat()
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


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] != "guard":
        raise SystemExit("Invalid emergency guard action")
    run(json.load(sys.stdin))
