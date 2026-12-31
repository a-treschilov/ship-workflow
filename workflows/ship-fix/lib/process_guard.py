"""Keep repository locks until an external process group has exited."""

import json
import importlib.util
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone


def run(argv, cwd, stdin, out, err, lock_fds, operation_directory, identifier, intent_sha256, deadline=None,
        *, extra_fds=(), env=None, on_ready=None):
    """Start a guarded process and return its actual wrapper exit status."""
    gate_read, gate_write = os.pipe()
    ready_read, ready_write = os.pipe()
    process = None
    guardian = None
    try:
        wrapper = [sys.executable, "-I", "-B", __file__, "exec", str(gate_read), json.dumps(argv)]
        process = subprocess.Popen(wrapper, cwd=cwd, stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                                   stdout=out, stderr=err, start_new_session=True, pass_fds=(gate_read, *extra_fds),
                                   env=env)
        os.close(gate_read)
        gate_read = None
        guard_args = {"group": process.pid, "ready_fd": ready_write, "directory_fd": operation_directory,
                      "identifier": identifier, "intent_sha256": intent_sha256, "deadline": deadline}
        guardian = subprocess.Popen([sys.executable, "-I", "-B", __file__, "guard", json.dumps(guard_args)],
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    start_new_session=True, pass_fds=(*lock_fds, ready_write, operation_directory))
        os.close(ready_write)
        ready_write = None
        ready_timeout = 10.0
        if deadline is not None:
            remaining = (datetime.fromisoformat(deadline.replace("Z", "+00:00")) - datetime.now(timezone.utc)).total_seconds()
            ready_timeout = min(ready_timeout, max(0.0, remaining))
        ready, _, _ = select.select([ready_read], [], [], ready_timeout)
        if not ready or os.read(ready_read, 1) != b"1":
            # The wrapper cannot execute while the gate is closed. Reap it
            # before terminating an unready guardian that could retain locks.
            os.close(gate_write)
            gate_write = None
            process.communicate(input=stdin.encode() if stdin is not None else None)
            if guardian.poll() is None:
                guardian.kill()
            guardian.wait()
            if deadline is not None and datetime.now(timezone.utc) >= datetime.fromisoformat(deadline.replace("Z", "+00:00")):
                return {"exit_code": None, "process_exit_code": process.returncode,
                        "error": "Autonomous deadline reached before dispatch"}
            raise OSError("Repository lock guardian failed to start")
        if deadline is not None and datetime.now(timezone.utc) >= datetime.fromisoformat(deadline.replace("Z", "+00:00")):
            os.close(gate_write)
            gate_write = None
            process.communicate(input=stdin.encode() if stdin is not None else None)
            if guardian.wait() != 0:
                raise OSError("Repository lock guardian failed before confirming process-group exit")
            return {"exit_code": None, "process_exit_code": process.returncode,
                    "error": "Autonomous deadline reached before dispatch"}
        os.write(gate_write, b"1")
        os.close(gate_write)
        gate_write = None
        if on_ready is not None:
            try:
                on_ready()
            except BaseException:
                # The recipient may have begun work without consuming the
                # handoff. Stop its group, but leave the operation uncertain;
                # a failed transfer alone cannot prove that nothing ran.
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                raise
        process.communicate(input=stdin.encode() if stdin is not None else None)
        if guardian.wait() != 0:
            raise OSError("Repository lock guardian failed before confirming process-group exit")
        end_fd = os.open(identifier + "-process-end.json", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=operation_directory)
        with os.fdopen(end_fd, "r", encoding="utf-8") as handle:
            end = json.load(handle)
        if end.get("deadline_expired") is True:
            return {"exit_code": None, "process_exit_code": process.returncode,
                    "error": "Autonomous deadline terminated the process group"}
        return {"exit_code": process.returncode, "error": None}
    except BaseException:
        if gate_write is not None:
            os.close(gate_write)
            gate_write = None
        if process is not None:
            process.wait()
        if guardian is not None and guardian.poll() is None:
            guardian.wait()
        raise
    finally:
        for descriptor in (gate_read, gate_write, ready_read, ready_write):
            if descriptor is not None:
                os.close(descriptor)


def exec_after_gate(gate, argv):
    try:
        proceed = os.read(gate, 1)
    finally:
        os.close(gate)
    if proceed != b"1":
        return 125
    try:
        os.execvpe(argv[0], argv, os.environ)
    except OSError as error:
        print(f"Cannot start agent: {error}", file=sys.stderr)
        return 127


def guard(arguments):
    spec = importlib.util.spec_from_file_location("ship_guard_journal", Path(__file__).with_name("operation_journal.py"))
    journal = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(journal)
    group, ready = arguments["group"], arguments["ready_fd"]
    directory, identifier = arguments["directory_fd"], arguments["identifier"]
    start_name = identifier + "-process.json"
    journal.publish_at(directory, start_name, {"schema_version": 1, "id": identifier, "group": group,
                       "intent_sha256": arguments["intent_sha256"],
                       "observed_at": datetime.now(timezone.utc).isoformat()})
    _, start_hash = journal.read_at(directory, start_name)
    os.write(ready, b"1")
    os.close(ready)
    deadline = arguments.get("deadline")
    if deadline is not None:
        deadline = datetime.fromisoformat(deadline.replace("Z", "+00:00"))
        if deadline.tzinfo is None or deadline.utcoffset() is None:
            raise ValueError("Process deadline requires a timezone")
    terminated_at = None
    killed = False
    while True:
        try:
            os.killpg(group, 0)
        except ProcessLookupError:
            end = {"schema_version": 1, "id": identifier, "group": group, "start_sha256": start_hash,
                   "observed_at": datetime.now(timezone.utc).isoformat()}
            if terminated_at is not None:
                end.update(deadline_expired=True, forced_kill=killed)
            try:
                end["stdout_sha256"] = journal.sha256_at(directory, identifier + "-stdout")
                end["stderr_sha256"] = journal.sha256_at(directory, identifier + "-stderr")
            except (OSError, ValueError) as error:
                end["output_error"] = str(error)
            journal.publish_at(directory, identifier + "-process-end.json", end)
            return 0
        except PermissionError:
            pass
        if deadline is not None and datetime.now(timezone.utc) >= deadline:
            if terminated_at is None:
                try:
                    os.killpg(group, signal.SIGTERM)
                except ProcessLookupError:
                    continue
                terminated_at = time.monotonic()
            elif not killed and time.monotonic() - terminated_at >= 5:
                try:
                    os.killpg(group, signal.SIGKILL)
                except ProcessLookupError:
                    continue
                killed = True
        time.sleep(.1)


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "exec":
        raise SystemExit(exec_after_gate(int(sys.argv[2]), json.loads(sys.argv[3])))
    if len(sys.argv) == 3 and sys.argv[1] == "guard":
        raise SystemExit(guard(json.loads(sys.argv[2])))
    raise SystemExit("Invalid guarded-process action")
