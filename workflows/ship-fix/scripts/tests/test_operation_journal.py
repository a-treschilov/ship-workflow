"""Exercise durable operation records with real processes and concurrent callers."""

import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch


MODULE = Path(__file__).resolve().parents[2] / "lib" / "operation_journal.py"
spec = importlib.util.spec_from_file_location("operation_journal", MODULE)
journal = importlib.util.module_from_spec(spec)
spec.loader.exec_module(journal)


class OperationJournalTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()

    def test_interrupted_exit_observation_guards_only_files_it_reads(self):
        identifier = "guarded-observation"
        intent = self.root / (identifier + "-intent.json")
        process = self.root / (identifier + "-process.json")
        journal.publish(intent, {"schema_version": 1, "id": identifier})
        intent_sha = journal.read(intent)[1]
        journal.publish(process, {"schema_version": 1, "id": identifier, "group": 123,
                                  "intent_sha256": intent_sha})
        process_sha = journal.read(process)[1]
        journal.publish(self.root / (identifier + "-process-end.json"),
                        {"schema_version": 1, "id": identifier, "group": 123, "start_sha256": process_sha})
        def guard(name):
            if name.endswith("-stdout"):
                raise ValueError("excluded output")
        observed = journal.inspect(self.root, identifier, guard=guard)
        self.assertEqual("exited", observed["process"]["status"])
        stdout, stderr = self.root / (identifier + "-stdout"), self.root / (identifier + "-stderr")
        stdout.write_bytes(b"output")
        stderr.write_bytes(b"")
        journal.publish(self.root / (identifier + "-result.json"),
                        {"schema_version": 1, "id": identifier, "intent_sha256": intent_sha,
                         "stdout_sha256": hashlib.sha256(b"output").hexdigest(),
                         "stderr_sha256": hashlib.sha256(b"").hexdigest()})
        with self.assertRaisesRegex(ValueError, "excluded output"):
            journal.inspect(self.root, identifier, guard=guard)
        with self.assertRaisesRegex(ValueError, "excluded result"):
            journal.inspect(self.root, identifier, guard=lambda name: (_ for _ in ()).throw(ValueError("excluded result"))
                            if name.endswith("-result.json") else None)

    def test_publication_rechecks_deadline_after_temporary_file_is_synced(self):
        destination = self.root / "authorization.json"
        original_fsync = journal.os.fsync
        synced = []
        def remember_sync(fd):
            original_fsync(fd)
            synced.append(True)
        def expired():
            self.assertTrue(synced)
            raise TimeoutError("deadline expired")
        with patch.object(journal.os, "fsync", side_effect=remember_sync):
            with self.assertRaisesRegex(TimeoutError, "deadline expired"):
                journal.publish(destination, {"status": "authorized"}, before_link=expired)
        self.assertFalse(destination.exists())
        self.assertFalse(list(self.root.glob(".operation-*.tmp")))

    def test_recovery_probe_execution_is_bounded_from_dispatch(self):
        run_deadline = datetime.now(timezone.utc) + timedelta(hours=1)
        modules = [Mock(), Mock()]
        modules[1].preflight = Mock()
        spec = Mock()
        before = datetime.now(timezone.utc)
        with patch.object(journal, "autonomous_deadline", return_value=run_deadline), \
             patch.object(journal, "validate_lock_fds"), \
             patch.object(journal, "exists_at", return_value=True), \
             patch.object(journal.importlib.util, "spec_from_file_location", return_value=spec), \
             patch.object(journal.importlib.util, "module_from_spec", side_effect=modules), \
             patch.object(journal.process_guard, "run", return_value={"exit_code": 0}) as run:
            journal.run_process(["/bin/true"], str(self.root), None, None, None,
                [{"path": "/lock", "mode": "exclusive"}], [4], 5, "recovery-probe-test", "a" * 64,
                "/run/contract.json", run_deadline.isoformat())
        after = datetime.now(timezone.utc)
        actual = datetime.fromisoformat(run.call_args.kwargs["deadline"])
        self.assertLessEqual(before + timedelta(seconds=10), actual)
        self.assertLessEqual(actual, after + timedelta(seconds=10))
        modules[1].preflight.assert_called_once()

    def test_attribution_preflight_failure_never_launches_the_agent(self):
        agent, check = Mock(), Mock()
        agent.load_task.return_value = {"argv": ["/bin/true"], "cwd": str(self.root), "prompt": "test", "locks": []}
        check.preflight.side_effect = ValueError("Failed check result changed before attribution execution")
        modules, spec = [agent, check], Mock()
        with patch.object(journal, "autonomous_deadline", return_value=None), \
             patch.object(journal, "validate_lock_fds"), \
             patch.object(journal.importlib.util, "spec_from_file_location", return_value=spec), \
             patch.object(journal.importlib.util, "module_from_spec", side_effect=modules), \
             patch.object(journal.process_guard, "run") as run:
            result = journal.run_process(["/bin/true"], str(self.root), "test", None, None, [], [], 5,
                                         "auto-slice-check-attribution-test", "a" * 64, "/run/contract.json")
        self.assertIn("Failed check result changed", result["error"])
        run.assert_not_called()
        check.preflight.assert_called_once()

    def test_completed_operation_is_not_executed_twice(self):
        counter = self.root / "counter"
        code = "import pathlib,sys; p=pathlib.Path(sys.argv[1]); p.write_text(p.read_text()+'x' if p.exists() else 'x')"
        argv = [sys.executable, "-c", code, str(counter)]
        first = journal.execute(self.root, "one", argv, self.root)
        second = journal.execute(self.root, "one", argv, self.root)
        self.assertEqual("finished", first["status"])
        self.assertEqual(0, first["result"]["exit_code"])
        self.assertEqual(first, second)
        self.assertEqual("x", counter.read_text())
        with self.assertRaisesRegex(ValueError, "different request"):
            journal.execute(self.root, "one", [sys.executable, "-c", "pass"], self.root)

    def test_guard_stops_running_process_group_at_deadline_and_records_it(self):
        marker = self.root / "started"
        output = self.root / "deadline-stdout"
        errors = self.root / "deadline-stderr"
        deadline = (datetime.now(timezone.utc) + timedelta(seconds=2)).isoformat()
        code = "import pathlib,sys,time; pathlib.Path(sys.argv[1]).touch(); time.sleep(60)"
        with journal.open_directory(self.root) as directory, output.open("wb") as out, errors.open("wb") as err:
            result = journal.process_guard.run([sys.executable, "-c", code, str(marker)], self.root, None,
                                               out, err, [], directory, "deadline", "a" * 64, deadline=deadline)
        self.assertTrue(marker.exists())
        self.assertIsNone(result["exit_code"])
        self.assertEqual(-signal.SIGTERM, result["process_exit_code"])
        ended = json.loads((self.root / "deadline-process-end.json").read_text())
        self.assertTrue(ended["deadline_expired"])
        self.assertFalse(ended["forced_kill"])

    def test_guard_handoff_streams_large_payload_after_start_without_exposing_writer(self):
        read_fd, write_fd = os.pipe()
        descriptors = [read_fd, write_fd]
        payload = b"x" * (256 * 1024)
        def send():
            os.close(descriptors[0])
            descriptors[0] = None
            try:
                remaining = memoryview(payload)
                while remaining:
                    remaining = remaining[os.write(descriptors[1], remaining):]
            finally:
                os.close(descriptors[1])
                descriptors[1] = None
        code = ("import os,sys; f=int(sys.argv[1]); data=b''\n"
                "while chunk:=os.read(f,65536): data+=chunk\n"
                "os.close(f); sys.exit(0 if len(data)==262144 else 1)")
        try:
            with journal.open_directory(self.root) as directory, \
                 (self.root / "out").open("wb") as out, (self.root / "err").open("wb") as err:
                result = journal.process_guard.run([sys.executable, "-c", code, str(read_fd)], self.root, None,
                    out, err, [], directory, "binding-stream", "a" * 64, extra_fds=(read_fd,), on_ready=send)
            self.assertEqual(0, result["exit_code"])
        finally:
            for descriptor in descriptors:
                if descriptor is not None:
                    os.close(descriptor)

    def test_handoff_times_out_if_the_reader_does_not_consume_data(self):
        read_fd, write_fd = os.pipe()
        try:
            start = time.monotonic()
            with self.assertRaisesRegex(TimeoutError, "did not consume"):
                journal.write_handoff(write_fd, b"x" * (256 * 1024), timeout=.1)
            self.assertLess(time.monotonic() - start, 3)
        finally:
            os.close(read_fd)
            os.close(write_fd)

    def test_guard_terminates_process_when_handoff_fails(self):
        def fail():
            raise BrokenPipeError("handoff closed")
        start = time.monotonic()
        with journal.open_directory(self.root) as directory, \
             (self.root / "out").open("wb") as out, (self.root / "err").open("wb") as err:
            with self.assertRaisesRegex(BrokenPipeError, "handoff closed"):
                journal.process_guard.run([sys.executable, "-c", "import time; time.sleep(60)"],
                    self.root, None, out, err, [], directory, "handoff-failed", "a" * 64, on_ready=fail)
        self.assertLess(time.monotonic() - start, 5)
        end = json.loads((self.root / "handoff-failed-process-end.json").read_text())
        self.assertEqual("handoff-failed", end["id"])

    def test_guard_does_not_dispatch_if_deadline_expires_during_startup(self):
        marker = self.root / "must-not-start"
        deadline = (datetime.now(timezone.utc) + timedelta(seconds=.25)).isoformat()
        original_select = journal.process_guard.select.select
        def delayed(*args):
            result = original_select(*args)
            time.sleep(.35)
            return result
        code = "from pathlib import Path; Path(%r).touch()" % str(marker)
        with journal.open_directory(self.root) as directory, \
             (self.root / "out").open("wb") as out, (self.root / "err").open("wb") as err, \
             patch.object(journal.process_guard.select, "select", side_effect=delayed):
            result = journal.process_guard.run([sys.executable, "-c", code], self.root, None,
                out, err, [], directory, "deadline-startup", "a" * 64, deadline=deadline)
        self.assertIn("deadline reached before dispatch", result["error"])
        self.assertFalse(marker.exists())

    def test_guard_readiness_wait_is_bounded_by_remaining_deadline(self):
        marker = self.root / "must-not-start"
        deadline = (datetime.now(timezone.utc) + timedelta(seconds=.3)).isoformat()
        def stalled(read, write, error, timeout):
            time.sleep(timeout)
            return [], [], []
        code = "from pathlib import Path; Path(%r).touch()" % str(marker)
        start = time.monotonic()
        with journal.open_directory(self.root) as directory, \
             (self.root / "out").open("wb") as out, (self.root / "err").open("wb") as err, \
             patch.object(journal.process_guard.select, "select", side_effect=stalled):
            result = journal.process_guard.run([sys.executable, "-c", code], self.root, None,
                out, err, [], directory, "deadline-readiness", "a" * 64, deadline=deadline)
        self.assertIn("deadline reached before dispatch", result["error"])
        self.assertLess(time.monotonic() - start, 3)
        self.assertFalse(marker.exists())

    def test_journal_binds_deadline_and_does_not_restart_expired_operation(self):
        marker = self.root / "started"
        code = "import pathlib,sys,time; pathlib.Path(sys.argv[1]).touch(); time.sleep(60)"
        argv = [sys.executable, "-c", code, str(marker)]
        locks = journal.repository_locks.paths([str(self.root)], write=True)
        deadline = (datetime.now(timezone.utc) + timedelta(seconds=2)).isoformat()
        worker = journal.start_worker(self.root, "bounded", argv, self.root, locks=locks, deadline=deadline)
        self.addCleanup(lambda: worker.poll() is None and worker.kill())
        self.assertEqual(0, worker.wait(timeout=15))
        self.assertTrue(marker.exists())
        result = journal.inspect(self.root, "bounded")
        self.assertEqual("finished", result["status"])
        self.assertIsNone(result["result"]["exit_code"])
        self.assertEqual(deadline, result["intent"]["deadline"])
        self.assertIsNone(journal.start_worker(self.root, "bounded", argv, self.root, locks=locks, deadline=deadline))
        with self.assertRaisesRegex(ValueError, "different request"):
            journal.start_worker(self.root, "bounded", argv, self.root, locks=locks,
                                 deadline=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())

    def test_deadline_expires_while_waiting_for_repository_lock(self):
        locks = journal.repository_locks.paths([str(self.root)], write=True)
        held = journal.acquire_repository_locks(locks)
        self.addCleanup(lambda: [os.close(fd) for fd in held])
        deadline = (datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat()
        worker = journal.start_worker(self.root, "waiting", [sys.executable, "-c", "pass"], self.root,
                                      locks=locks, deadline=deadline)
        self.addCleanup(lambda: worker.poll() is None and worker.kill())
        self.assertNotEqual(0, worker.wait(timeout=10))
        self.assertEqual("absent", journal.inspect(self.root, "waiting")["status"])
        self.assertIn("deadline reached", (self.root / "waiting-worker-stderr").read_text())

    def test_guard_force_stops_process_that_ignores_deadline_signal(self):
        marker = self.root / "started"
        output = self.root / "forced-stdout"
        errors = self.root / "forced-stderr"
        deadline = (datetime.now(timezone.utc) + timedelta(seconds=2)).isoformat()
        code = ("import pathlib,signal,sys,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); "
                "pathlib.Path(sys.argv[1]).touch(); time.sleep(60)")
        with journal.open_directory(self.root) as directory, output.open("wb") as out, errors.open("wb") as err:
            result = journal.process_guard.run([sys.executable, "-c", code, str(marker)], self.root, None,
                                               out, err, [], directory, "forced", "b" * 64, deadline=deadline)
        self.assertTrue(marker.exists())
        self.assertIsNone(result["exit_code"])
        self.assertEqual(-signal.SIGKILL, result["process_exit_code"])
        ended = json.loads((self.root / "forced-process-end.json").read_text())
        self.assertTrue(ended["deadline_expired"])
        self.assertTrue(ended["forced_kill"])

    def test_deadline_is_not_success_when_process_handles_sigterm_with_exit_zero(self):
        marker = self.root / "started"
        output = self.root / "handled-stdout"
        errors = self.root / "handled-stderr"
        deadline = (datetime.now(timezone.utc) + timedelta(seconds=2)).isoformat()
        code = ("import pathlib,signal,sys,time; signal.signal(signal.SIGTERM,lambda *_:sys.exit(0)); "
                "pathlib.Path(sys.argv[1]).touch(); time.sleep(60)")
        with journal.open_directory(self.root) as directory, output.open("wb") as out, errors.open("wb") as err:
            result = journal.process_guard.run([sys.executable, "-c", code, str(marker)], self.root, None,
                                               out, err, [], directory, "handled", "c" * 64, deadline=deadline)
        self.assertTrue(marker.exists())
        self.assertIsNone(result["exit_code"])
        self.assertEqual(0, result["process_exit_code"])
        self.assertIn("deadline", result["error"])

    def test_deadline_guard_and_lock_survive_worker_death(self):
        marker = self.root / "started"
        journal.publish(self.root / "orphan-intent.json", {"schema_version": 1, "id": "orphan"})
        _, intent_hash = journal.read(self.root / "orphan-intent.json")
        script = ("import fcntl,importlib.util,os,sys; from datetime import datetime,timedelta,timezone; "
                  "s=importlib.util.spec_from_file_location('guard',sys.argv[1]); "
                  "m=importlib.util.module_from_spec(s); s.loader.exec_module(m); "
                  "d=os.open(sys.argv[2],os.O_RDONLY); lock=os.open(sys.argv[2]+'/guard.lock',os.O_CREAT|os.O_RDWR,0o600); "
                  "fcntl.flock(lock,fcntl.LOCK_EX); "
                  "out=open(sys.argv[2]+'/orphan-stdout','wb'); err=open(sys.argv[2]+'/orphan-stderr','wb'); "
                  "child='import pathlib,sys,time; pathlib.Path(sys.argv[1]).touch(); time.sleep(60)'; "
                  "m.run([sys.executable,'-c',child,sys.argv[3]],sys.argv[2],None,out,err,[lock],d,'orphan',sys.argv[4],"
                  "deadline=(datetime.now(timezone.utc)+timedelta(seconds=4)).isoformat())")
        guard_path = MODULE.with_name("process_guard.py")
        worker = subprocess.Popen([sys.executable, "-I", "-B", "-c", script, str(guard_path), str(self.root), str(marker), intent_hash])
        self.addCleanup(lambda: worker.poll() is None and worker.kill())
        limit = time.monotonic() + 10
        while not marker.exists() and time.monotonic() < limit:
            time.sleep(.02)
        self.assertTrue(marker.exists())
        worker.kill()
        worker.wait(timeout=5)
        lock = os.open(self.root / "guard.lock", os.O_RDWR)
        self.addCleanup(os.close, lock)
        with self.assertRaises(BlockingIOError):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        end_path = self.root / "orphan-process-end.json"
        limit = time.monotonic() + 15
        while not end_path.exists() and time.monotonic() < limit:
            time.sleep(.05)
        self.assertTrue(end_path.exists())
        self.assertTrue(json.loads(end_path.read_text())["deadline_expired"])
        observed = journal.inspect(self.root, "orphan")
        self.assertEqual("uncertain", observed["status"])
        self.assertTrue(observed["process"]["deadline_expired"])
        self.assertFalse(observed["process"]["forced_kill"])
        limit = time.monotonic() + 5
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= limit:
                    raise
                time.sleep(.02)

    def test_concurrent_calls_execute_once(self):
        counter = self.root / "counter"
        code = "import pathlib,sys,time; time.sleep(.1); p=pathlib.Path(sys.argv[1]); p.write_text(p.read_text()+'x' if p.exists() else 'x')"
        argv = [sys.executable, "-c", code, str(counter)]
        results, errors = [], []

        def execute():
            try:
                results.append(journal.execute(self.root, "race", argv, self.root))
            except Exception:
                errors.append((traceback.format_exc(), self.root.exists(), list(self.root.iterdir()) if self.root.exists() else []))

        threads = [threading.Thread(target=execute) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertFalse(errors, errors)
        self.assertEqual(2, len(results))
        self.assertEqual(results[0], results[1])
        self.assertEqual("x", counter.read_text())

    def test_shared_file_retries_a_removal_between_create_and_open(self):
        original_open = os.open
        calls = []

        def race(path, flags, *args, **kwargs):
            calls.append(flags)
            if len(calls) == 1:
                raise FileExistsError("another caller created the file")
            if len(calls) == 2:
                raise FileNotFoundError("the file was removed before open")
            return original_open(path, flags, *args, **kwargs)

        with journal.open_directory(self.root) as directory:
            with patch.object(journal.descriptor_paths.os, "open", side_effect=race):
                fd = journal.descriptor_paths.open_shared_file("shared.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                                                               0o600, dir_fd=directory)
                os.close(fd)
        self.assertEqual(3, len(calls))
        self.assertTrue((self.root / "shared.lock").is_file())

    def test_incomplete_operation_remains_uncertain(self):
        intent, _, _, _ = journal.operation_paths(self.root, "interrupted")
        argv = [sys.executable, "-c", "raise Exception('must not run')"]
        journal.publish(intent, {"argv": argv, "cwd": str(self.root), "stdin_sha256": None})
        result = journal.execute(self.root, "interrupted", argv, self.root)
        self.assertEqual("uncertain", result["status"])
        self.assertFalse((self.root / "interrupted-result.json").exists())

    def test_running_operation_is_distinct_from_interrupted(self):
        marker = self.root / "started"
        code = "import pathlib,sys,time; pathlib.Path(sys.argv[1]).touch(); time.sleep(.5)"
        thread = threading.Thread(target=journal.execute,
                                  args=(self.root, "running", [sys.executable, "-c", code, str(marker)], self.root))
        thread.start()
        self.addCleanup(thread.join)
        deadline = time.monotonic() + 5
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(marker.exists())
        self.assertEqual("running", journal.inspect(self.root, "running")["status"])
        thread.join(5)
        self.assertEqual("finished", journal.inspect(self.root, "running")["status"])

    def test_finished_operation_remains_readable_while_another_reader_holds_the_lock(self):
        journal.execute(self.root, "finished", [sys.executable, "-c", "print('done')"], self.root)
        descriptor = os.open(self.root / "finished.lock", os.O_RDONLY)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
            self.assertEqual("finished", journal.inspect(self.root, "finished")["status"])
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual("running", journal.inspect(self.root, "finished")["status"])
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)

    def test_worker_crash_does_not_repeat_an_operation(self):
        marker = self.root / "started"
        child = "import pathlib,sys,time; pathlib.Path(sys.argv[1]).touch(); time.sleep(.5)"
        argv = [sys.executable, "-c", child, str(marker)]
        worker = ("import importlib.util,sys; s=importlib.util.spec_from_file_location('journal',sys.argv[1]); "
                  "m=importlib.util.module_from_spec(s); s.loader.exec_module(m); "
                  "m.execute(sys.argv[2], 'crash', sys.argv[3:], sys.argv[2])")
        process = subprocess.Popen([sys.executable, "-I", "-B", "-c", worker, str(MODULE), str(self.root), *argv])
        self.addCleanup(lambda: process.poll() is None and process.kill())
        deadline = time.monotonic() + 5
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(marker.exists())
        os.kill(process.pid, signal.SIGKILL)
        process.wait(timeout=5)
        self.assertEqual("uncertain", journal.inspect(self.root, "crash")["status"])
        self.assertEqual("uncertain", journal.execute(self.root, "crash", argv, self.root)["status"])

    def test_detached_worker_completes_after_requester_exits(self):
        marker = self.root / "completed"
        child = "import pathlib,sys,time; time.sleep(.2); pathlib.Path(sys.argv[1]).write_text('done')"
        argv = [sys.executable, "-c", child, str(marker)]
        parent = ("import importlib.util,sys; s=importlib.util.spec_from_file_location('journal',sys.argv[1]); "
                  "m=importlib.util.module_from_spec(s); s.loader.exec_module(m); "
                  "m.start_worker(sys.argv[2], 'detached', sys.argv[3:], sys.argv[2])")
        process = subprocess.run([sys.executable, "-I", "-B", "-c", parent, str(MODULE), str(self.root), *argv],
                                 timeout=5, capture_output=True)
        self.assertEqual(0, process.returncode, process.stderr.decode())
        deadline = time.monotonic() + 5
        result = {"status": "absent"}
        while result["status"] != "finished" and time.monotonic() < deadline:
            time.sleep(.02)
            result = journal.inspect(self.root, "detached")
        self.assertEqual("finished", result["status"])
        self.assertEqual(0, result["result"]["exit_code"])
        self.assertEqual("done", marker.read_text())

    def test_detached_start_reserves_operation_before_return_and_never_spawns_a_duplicate(self):
        counter = self.root / "counter"
        code = ("import pathlib,sys,time; p=pathlib.Path(sys.argv[1]); "
                "p.write_text(p.read_text()+'x' if p.exists() else 'x'); time.sleep(.5)")
        argv = [sys.executable, "-c", code, str(counter)]
        worker = journal.start_worker(self.root, "reserved", argv, self.root)
        self.addCleanup(lambda: worker.poll() is None and worker.kill())
        self.assertEqual("running", journal.inspect(self.root, "reserved")["status"])
        self.assertIsNone(journal.start_worker(self.root, "reserved", argv, self.root))
        with self.assertRaisesRegex(ValueError, "different worker request"):
            journal.start_worker(self.root, "reserved", [sys.executable, "-c", "pass"], self.root)
        self.assertEqual(0, worker.wait(timeout=10))
        self.assertEqual("x", counter.read_text())
        self.assertIsNone(journal.start_worker(self.root, "reserved", argv, self.root))
        self.assertEqual("x", counter.read_text())

    def test_inherited_lock_must_match_the_operation_lock_file(self):
        (self.root / "bound.lock").touch()
        unrelated = self.root / "unrelated.lock"
        fd = os.open(unrelated, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            with self.assertRaisesRegex(ValueError, "lock was replaced"):
                journal.execute(self.root, "bound", [sys.executable, "-c", "pass"], self.root,
                                inherited_lock=fd)
        finally:
            os.close(fd)
        self.assertFalse((self.root / "bound-intent.json").exists())

    def test_worker_failure_before_intent_has_a_run_local_diagnostic(self):
        locks = journal.repository_locks.paths([str(self.root)], write=True)
        journal.repository_locks.directory(create=True)
        invalid_lock = Path(locks[0]["path"])
        invalid_lock.mkdir()
        self.addCleanup(invalid_lock.rmdir)
        worker = journal.start_worker(self.root, "bad-lock", [sys.executable, "-c", "pass"], self.root, locks=locks)
        self.assertNotEqual(0, worker.wait(timeout=10))
        self.assertEqual("absent", journal.inspect(self.root, "bad-lock")["status"])
        self.assertIn("Is a directory", (self.root / "bad-lock-worker-stderr").read_text())

    def test_worker_diagnostic_cannot_follow_a_symlink(self):
        target = self.root / "protected"
        target.write_text("unchanged")
        (self.root / "bad-worker-stderr").symlink_to(target)
        with self.assertRaises(OSError):
            journal.start_worker(self.root, "bad", [sys.executable, "-c", "pass"], self.root)
        self.assertEqual("unchanged", target.read_text())

    def test_worker_diagnostic_must_be_private_and_not_hard_linked(self):
        target = self.root / "target"
        target.write_text("unchanged")
        diagnostic = self.root / "bad-worker-stderr"
        os.link(target, diagnostic)
        with self.assertRaisesRegex(ValueError, "Invalid operation worker diagnostic"):
            journal.start_worker(self.root, "bad", [sys.executable, "-c", "pass"], self.root)
        diagnostic.unlink()
        diagnostic.write_text("")
        diagnostic.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "Invalid operation worker diagnostic"):
            journal.start_worker(self.root, "bad", [sys.executable, "-c", "pass"], self.root)
        self.assertEqual("unchanged", target.read_text())

    def test_repository_lock_survives_worker_crash_until_child_exits(self):
        locks = journal.repository_locks.paths([str(self.root)], write=True)
        started = self.root / "first-started"
        release = self.root / "release"
        second_started = self.root / "second-started"
        first_code = ("import os,pathlib,sys,time; os.closerange(3,1024); pathlib.Path(sys.argv[1]).touch(); "
                      "p=pathlib.Path(sys.argv[2]); "
                      "exec('while not p.exists():\\n time.sleep(.02)')")
        first = journal.start_worker(self.root, "first", [sys.executable, "-c", first_code, str(started), str(release)],
                                     self.root, locks=locks)
        self.addCleanup(lambda: release.touch())
        self.addCleanup(lambda: first.poll() is None and first.kill())
        deadline = time.monotonic() + 10
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(started.exists())
        first.kill()
        first.wait(timeout=5)
        interrupted = journal.inspect(self.root, "first")
        self.assertEqual("uncertain", interrupted["status"])
        self.assertEqual("unconfirmed", interrupted["process"]["status"])
        second_code = "import pathlib,sys; pathlib.Path(sys.argv[1]).touch()"
        second = journal.start_worker(self.root, "second", [sys.executable, "-c", second_code, str(second_started)],
                                      self.root, locks=locks)
        self.addCleanup(lambda: second.poll() is None and second.kill())
        time.sleep(.3)
        self.assertFalse(second_started.exists())
        release.touch()
        self.assertEqual(0, second.wait(timeout=10))
        self.assertTrue(second_started.exists())
        finished_group = journal.inspect(self.root, "first")
        self.assertEqual("uncertain", finished_group["status"])
        self.assertEqual("exited", finished_group["process"]["status"])
        marker = self.root / "first-process.json"
        marker.write_bytes(marker.read_bytes() + b" ")
        with self.assertRaisesRegex(ValueError, "process end binding"):
            journal.inspect(self.root, "first")

    def test_shared_repository_readers_can_run_together(self):
        locks = journal.repository_locks.paths([str(self.root)], write=False)
        first_started, second_started, release = (self.root / name for name in ("first", "second", "release"))
        code = ("import pathlib,sys,time; pathlib.Path(sys.argv[1]).touch(); "
                "p=pathlib.Path(sys.argv[2]); "
                "exec('while not p.exists():\\n time.sleep(.02)')")
        workers = [journal.start_worker(self.root, identifier,
                   [sys.executable, "-c", code, str(marker), str(release)], self.root, locks=locks)
                   for identifier, marker in (("read-one", first_started), ("read-two", second_started))]
        self.addCleanup(lambda: release.touch())
        for worker in workers:
            self.addCleanup(lambda worker=worker: worker.poll() is None and worker.kill())
        deadline = time.monotonic() + 10
        while not (first_started.exists() and second_started.exists()) and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(first_started.exists() and second_started.exists())
        release.touch()
        for worker in workers:
            self.assertEqual(0, worker.wait(timeout=10))

    def test_agent_does_not_start_if_lock_guardian_cannot_start(self):
        marker = self.root / "must-not-exist"
        locks = journal.repository_locks.paths([str(self.root)], write=True)
        code = "import pathlib,sys; pathlib.Path(sys.argv[1]).touch()"
        original_popen = subprocess.Popen
        calls = []

        def fail_guardian(*args, **kwargs):
            calls.append(args)
            if len(calls) == 2:
                raise OSError("guardian unavailable")
            return original_popen(*args, **kwargs)

        with patch.object(journal.process_guard.subprocess, "Popen", side_effect=fail_guardian):
            with self.assertRaisesRegex(OSError, "guardian unavailable"):
                journal.execute(self.root, "no-guard", [sys.executable, "-c", code, str(marker)], self.root,
                                locks=locks)
        self.assertFalse(marker.exists())
        self.assertEqual("uncertain", journal.inspect(self.root, "no-guard")["status"])

    def test_output_tampering_is_detected(self):
        journal.execute(self.root, "output", [sys.executable, "-c", "print('hello')"], self.root)
        (self.root / "output-stdout").write_text("replacement")
        with self.assertRaisesRegex(ValueError, "output changed"):
            journal.inspect(self.root, "output")

    def test_output_symlink_is_not_followed(self):
        journal.execute(self.root, "symlink", [sys.executable, "-c", "print('hello')"], self.root)
        output = self.root / "symlink-stdout"
        target = self.root / "target"
        target.write_text("hello\n")
        output.unlink()
        output.symlink_to(target)
        with self.assertRaises(OSError):
            journal.inspect(self.root, "symlink")

    def test_spawn_failure_is_a_recorded_observation(self):
        result = journal.execute(self.root, "missing", [str(self.root / "missing")], self.root)
        self.assertEqual("finished", result["status"])
        self.assertIsNone(result["result"]["exit_code"])
        self.assertTrue(result["result"]["error"])


if __name__ == "__main__":
    unittest.main()
