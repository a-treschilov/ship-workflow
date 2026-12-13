"""Run the repository test suite in isolated, dynamically scheduled groups."""

import argparse
import ast
import concurrent.futures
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
import unittest
from collections import defaultdict

HERE = Path(__file__).resolve().parent
_categories_spec = importlib.util.spec_from_file_location("ship_test_categories", HERE / "suite_categories.py")
categories = importlib.util.module_from_spec(_categories_spec)
_categories_spec.loader.exec_module(categories)
FAST = ("test_agent_models", "test_agent_models_unit", "test_ocx_models", "test_ocx_models_unit", "test_roundtrip_audit", "test_ship_agents",
        "test_ship_insights", "test_ship_pricing", "test_ship_pricing_unit", "test_ship_report",
        "test_ship_report_unit", "test_workflow_contract", "test_workflow_contract_unit")


def flatten(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from flatten(test)
        else:
            yield test


def groups(suite, *, batch_size=None):
    modules = defaultdict(list)
    for test in flatten(suite):
        modules[type(test).__module__].append(test)
    batches = []
    for module_name, tests in modules.items():
        module = sys.modules[module_name]
        shared_module = any(hasattr(module, name) for name in ("setUpModule", "tearDownModule"))
        independent_discovery = getattr(module, "ship_test_independent_load_tests", False) is True
        custom_discovery = hasattr(module, "load_tests") and not independent_discovery
        if shared_module or (batch_size is None and custom_discovery):
            batches.append([test.id() for test in tests])
            continue
        classes = defaultdict(list)
        for test in tests:
            classes[type(test)].append(test.id())
        for cls, ids in classes.items():
            shared = any(getattr(cls, name).__func__ is not getattr(unittest.TestCase, name).__func__
                         for name in ("setUpClass", "tearDownClass"))
            size = len(ids) if shared else (batch_size if batch_size is not None else getattr(cls, "ship_test_batch_size", 8))
            if type(size) is not int or size < 1:
                raise ValueError(f"Invalid test batch size for {cls.__name__}")
            batches.extend(ids[start:start + size] for start in range(0, len(ids), size))
    batches.sort(key=lambda batch: (not batch[0].startswith("test_first_run."), batch[0]))
    return batches


def shard_groups(batches, index, count):
    """Distribute complete fixture groups deterministically without dropping duplicates."""
    return [batch for number, batch in enumerate(batches) if number % count == index]


def discovery_selection(names, index, count, buckets, weights=None):
    """Allocate more shards to discovery buckets with more estimated tests."""
    modules = [[] for _ in range(buckets)]
    for number, name in enumerate(sorted(names)):
        modules[number % buckets].append(name)
    weights = weights or {}
    sizes = [sum(weights.get(name, 1) for name in group) for group in modules]
    allocation = list(range(buckets))
    assigned = [1] * buckets
    for _ in range(count - buckets):
        bucket = max(range(buckets), key=lambda item: (sizes[item] / assigned[item], -item))
        allocation.append(bucket)
        assigned[bucket] += 1
    bucket = allocation[index]
    return modules[bucket], allocation[:index].count(bucket), assigned[bucket]


def estimated_test_counts(names):
    """Estimate module sizes without importing test modules or changing discovery."""
    counts = {}
    for name in names:
        tree = ast.parse((HERE / name).read_bytes(), filename=name)
        counts[name] = max(1, sum(isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                                  and node.name.startswith("test_") for node in ast.walk(tree)))
    return counts


class PartitionedLoader(unittest.TestLoader):
    """Apply unittest's normal discovery and load_tests pattern to selected files."""

    def __init__(self, names):
        super().__init__()
        self.names = frozenset(names)

    def _match_path(self, path, full_path, pattern):
        return path in self.names and super()._match_path(path, full_path, pattern)


def worker(ids, result_path):
    suite = unittest.defaultTestLoader.loadTestsFromNames(ids)
    result = unittest.TextTestRunner(verbosity=1).run(suite)
    Path(result_path).write_text(json.dumps({"run": result.testsRun, "skipped": len(result.skipped)}))
    return 0 if result.wasSuccessful() else 1


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--fast", action="store_true")
    parser.add_argument("--category", choices=categories.CATEGORIES,
                        help="run unit, integration (including unclassified), or only unclassified tests")
    parser.add_argument("--batch-size", type=int, help="maximum tests per group without shared fixtures")
    parser.add_argument("--shard-index", type=int, default=0, help="zero-based shard index")
    parser.add_argument("--shard-count", type=int, default=1, help="number of complete-suite shards")
    parser.add_argument("--discovery-buckets", type=int, default=1,
                        help="partition test-module discovery across shards")
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("--result")
    parser.add_argument("ids", nargs="*")
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error("--jobs must be positive")
    if args.batch_size is not None and args.batch_size < 1:
        parser.error("--batch-size must be positive")
    if args.shard_count < 1 or not 0 <= args.shard_index < args.shard_count:
        parser.error("--shard-index must be between zero and --shard-count minus one")
    if (args.discovery_buckets < 1 or args.shard_count % args.discovery_buckets
            or (args.fast and args.discovery_buckets != 1)):
        parser.error("--discovery-buckets must divide --shard-count and cannot be used with --fast")
    if args.ids and not args.worker and (args.fast or args.discovery_buckets != 1):
        parser.error("test identifiers cannot be combined with --fast or --discovery-buckets")
    if args.fast and args.category:
        parser.error("--fast cannot be combined with --category")
    os.chdir(HERE)
    sys.path.insert(0, str(HERE))
    if args.worker:
        return worker(args.ids, args.result)
    with tempfile.TemporaryDirectory(prefix="ship-tests-") as scratch:
        scratch = str(Path(scratch).resolve())
        os.environ["SHIP_TEST_TMPDIR"] = scratch
        discovery_started = time.monotonic()
        loader = unittest.TestLoader()
        shard_index, shard_count = args.shard_index, args.shard_count
        if args.discovery_buckets > 1:
            nested = [p for p in HERE.rglob("test_*.py") if p.parent != HERE and "__pycache__" not in p.parts]
            if nested:
                raise ValueError("Partitioned discovery requires test modules directly in the test directory")
            names = [p.name for p in HERE.glob("test_*.py") if p.stem.isidentifier()]
            names, shard_index, shard_count = discovery_selection(
                names, args.shard_index, args.shard_count, args.discovery_buckets, estimated_test_counts(names))
            loader = PartitionedLoader(names)
            suite = loader.discover(str(HERE), "test_*.py")
        else:
            suite = (loader.loadTestsFromNames(args.ids) if args.ids else
                     loader.loadTestsFromNames(FAST) if args.fast else loader.discover(str(HERE), "test_*.py"))
        discovery_seconds = time.monotonic() - discovery_started
        print(f"Discovery completed in {discovery_seconds:.2f}s", flush=True)
        if loader.errors:
            return 0 if unittest.TextTestRunner().run(suite).wasSuccessful() else 1
        if args.category:
            suite = unittest.TestSuite(test for test in flatten(suite) if categories.matches(test, args.category))
        if args.jobs == 1 and args.shard_count == 1 and args.batch_size is None:
            return 0 if unittest.TextTestRunner().run(suite).wasSuccessful() else 1
        batches = shard_groups(groups(suite, batch_size=args.batch_size), shard_index, shard_count)
        if not batches:
            print(f"Shard {args.shard_index}/{args.shard_count} has no tests")
            return 0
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
                if args.shard_count > 1:
                    print(f"\nStarting {ids[0]}", flush=True)
                batch_started = time.monotonic()
                process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                           text=True, env=env, start_new_session=True)
                active.add(process)
            output, _ = process.communicate()
            with lock:
                active.remove(process)
                if args.shard_count > 1:
                    print(f"\nFinished {ids[0]} in {time.monotonic() - batch_started:.2f}s", flush=True)
            elapsed = time.monotonic() - batch_started
            result = json.loads(result_path.read_text()) if result_path.exists() else {"run": 0, "skipped": 0}
            return process.returncode, result, output, ids, elapsed

        executor = concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs)
        futures = [executor.submit(run_batch, item) for item in enumerate(batches)]
        failures = []
        timings = []
        total = skipped = 0
        try:
            for future in concurrent.futures.as_completed(futures):
                outcome = future.result()
                if outcome is None:
                    continue
                code, result, output, ids, elapsed = outcome
                timings.append((elapsed, ids[0]))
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
        print("Slowest groups:")
        for elapsed, name in sorted(timings, reverse=True)[:10]:
            print(f"  {elapsed:.2f}s  {name}")
        return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
