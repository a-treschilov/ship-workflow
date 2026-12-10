"""Run the repository test suite in isolated, dynamically scheduled groups."""

import argparse
import concurrent.futures
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections import defaultdict

HERE = Path(__file__).resolve().parent
FAST = ("test_agent_models", "test_ocx_models", "test_roundtrip_audit", "test_ship_agents",
        "test_ship_insights", "test_ship_pricing", "test_ship_report", "test_workflow_contract")


def flatten(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from flatten(test)
        else:
            yield test


def groups(suite):
    modules = defaultdict(list)
    for test in flatten(suite):
        modules[type(test).__module__].append(test)
    batches = []
    for module_name, tests in modules.items():
        module = sys.modules[module_name]
        if any(hasattr(module, name) for name in ("setUpModule", "tearDownModule", "load_tests")):
            batches.append([test.id() for test in tests])
            continue
        classes = defaultdict(list)
        for test in tests:
            classes[type(test)].append(test.id())
        for cls, ids in classes.items():
            shared = any(getattr(cls, name).__func__ is not getattr(unittest.TestCase, name).__func__
                         for name in ("setUpClass", "tearDownClass"))
            size = len(ids) if shared else getattr(cls, "ship_test_batch_size", 8)
            if type(size) is not int or size < 1:
                raise ValueError(f"Invalid test batch size for {cls.__name__}")
            batches.extend(ids[start:start + size] for start in range(0, len(ids), size))
    batches.sort(key=lambda batch: (not batch[0].startswith("test_first_run."), batch[0]))
    return batches


def worker(ids, result_path):
    suite = unittest.defaultTestLoader.loadTestsFromNames(ids)
    result = unittest.TextTestRunner(verbosity=1).run(suite)
    Path(result_path).write_text(json.dumps({"run": result.testsRun, "skipped": len(result.skipped)}))
    return 0 if result.wasSuccessful() else 1


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--fast", action="store_true")
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("--result")
    parser.add_argument("ids", nargs="*")
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error("--jobs must be positive")
    os.chdir(HERE)
    sys.path.insert(0, str(HERE))
    if args.worker:
        return worker(args.ids, args.result)
    with tempfile.TemporaryDirectory(prefix="ship-tests-") as scratch:
        os.environ["SHIP_TEST_TMPDIR"] = scratch
        loader = unittest.TestLoader()
        suite = loader.loadTestsFromNames(FAST) if args.fast else loader.discover(str(HERE), "test_*.py")
        if loader.errors:
            return 0 if unittest.TextTestRunner().run(suite).wasSuccessful() else 1
        if args.jobs == 1:
            return 0 if unittest.TextTestRunner().run(suite).wasSuccessful() else 1
        batches = groups(suite)
        active = set()
        lock = threading.Lock()
        interrupted = threading.Event()
        started = time.monotonic()

        def run_batch(item):
            number, ids = item
            if interrupted.is_set():
                return None
            directory = Path(scratch) / str(number)
            directory.mkdir()
            result_path = directory / "result.json"
            env = dict(os.environ, SHIP_TEST_TMPDIR=str(directory))
            command = [sys.executable, "-I", "-B", str(HERE / "run_tests.py"), "--worker",
                       "--result", str(result_path), *ids]
            with lock:
                if interrupted.is_set():
                    return None
                process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                           text=True, env=env, start_new_session=True)
                active.add(process)
            output, _ = process.communicate()
            with lock:
                active.remove(process)
            result = json.loads(result_path.read_text()) if result_path.exists() else {"run": 0, "skipped": 0}
            return process.returncode, result, output, ids

        executor = concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs)
        futures = [executor.submit(run_batch, item) for item in enumerate(batches)]
        failures = []
        total = skipped = 0
        try:
            for future in concurrent.futures.as_completed(futures):
                outcome = future.result()
                if outcome is None:
                    continue
                code, result, output, ids = outcome
                total += result["run"]
                skipped += result["skipped"]
                if code:
                    failures.append((ids, output))
                print(f"\rGroups {sum(f.done() for f in futures)}/{len(futures)}", end="", flush=True)
        except KeyboardInterrupt:
            interrupted.set()
            with lock:
                for process in active:
                    try:
                        os.killpg(process.pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
            for future in futures:
                future.cancel()
            executor.shutdown(wait=True, cancel_futures=True)
            print("\nInterrupted", file=sys.stderr)
            return 130
        executor.shutdown()
        print()
        for ids, output in failures:
            print(f"FAILED group {ids[0]}\n{output}", file=sys.stderr)
        print(f"Ran {total} tests in {time.monotonic() - started:.2f}s (skipped={skipped}, failed groups={len(failures)})")
        return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
