"""Isolated opt-in runner fixtures; never use product resources or live runs."""

import copy
import importlib.util
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "ship_checks.py"
spec = importlib.util.spec_from_file_location("ship_checks", SCRIPT)
checks = importlib.util.module_from_spec(spec)
spec.loader.exec_module(checks)
state = checks.state
workflow = checks.workflow

RUNNER_SCRIPT = Path(__file__).resolve().parents[1] / "ship_run_checks.py"
runner_spec = importlib.util.spec_from_file_location("ship_run_checks", RUNNER_SCRIPT)
runner = importlib.util.module_from_spec(runner_spec)
runner_spec.loader.exec_module(runner)


class CheckTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ["SHIP_TEST_TMPDIR"], prefix="check-runner-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.repo = self.root / "source"
        self.repo.mkdir()
        (self.repo / "source.txt").write_text("before\n")
        self.run_dir = self.root / "run-1"
        self.run_dir.mkdir()
        self.scope = self.save("scope.json", ["source.txt"])
        self.path = self.run_dir / "contract.json"
        self.contract = {
            "schema_version": 2, "workflow": "fix", "run_id": "run-1", "repos": ["api"],
            "repo_paths": {"api": str(self.repo)},
            "criteria": [{"id": "fix.ac-1", "kind": "empirical", "mandatory": True,
                          "repos": ["api"], "requirement": "correct output", "source": "fixture",
                          "verification": "assert observable output", "environment": "fixture", "data_scope": "synthetic"}],
            "required_gates": {"api": [self.entry("gate.tests")]},
            "pre_review_checks": {"api": [self.entry("early.tests")]},
            "preflight_checks": {"api": [self.entry("env.tests")]},
            "required_passes": {"api": ["logic"]}, "prerequisites": [], "cross_repo_contracts": [],
            "acceptance": {"original_scenario": "fixture", "expected_behavior": "correct output",
                           "non_goals": "no side effects", "mode": "improvement", "criterion_ids": ["fix.ac-1"]},
            "telemetry_policy": {"repair_phase_required": True, "end_reason_required": True},
        }
        self.persist()

    def entry(self, identifier, code="print('ok')"):
        return {"id": identifier, "kind": "empirical", "argv": [sys.executable, "-I", "-B", "-c", code],
                "verification": "fixture command exits zero", "execution": {"cwd": ".", "timeout_seconds": 5}}

    def save(self, name, data):
        path = self.run_dir / name
        path.write_text(json.dumps(data))
        return str(path)

    def persist(self):
        self.path.write_text(json.dumps(self.contract))

    def setup_code(self, code):
        self.contract["required_gates"]["api"][0] = self.entry("gate.tests", code)
        self.persist()

    def describe(self, **kwargs):
        values = dict(contract_path=str(self.path), repo="api", group="required_gates", check_id="gate.tests",
                      scope_path=self.scope, attempt="attempt-1", environment="fixture", data_scope="synthetic")
        values.update(kwargs)
        return checks.describe(**values)

    def run_check(self, **kwargs):
        spec = self.describe(**kwargs)
        return spec, checks.run(spec, spec["spec_digest"])

    def load(self, spec, name):
        return state.load(Path(spec["output_dir"]) / name)

    def test_success_sealed_evidence_and_telemetry(self):
        spec, (code, result) = self.run_check(output_policy="redact")
        self.assertEqual(code, 0)
        self.assertEqual(result["child_returncode"], 0)
        evidence = self.load(spec, "evidence.json")
        self.assertEqual(evidence["producer"], "orchestrator")
        self.assertEqual([c["id"] for c in evidence["claims"]], ["gate.tests"])
        self.assertIn("ok", self.load(spec, "stdout.json")["text"])
        phase = self.run_dir / "telemetry" / (spec["phase_id"] + "-end.json")
        self.assertEqual(state.load(phase)["status"], "passed")
        self.assertFalse((self.run_dir / "api").exists())
        workflow.proof(self.contract, "api", result["evidence_path"], self.load(spec, "after.json"),
                       "gate.tests", "orchestrator")
        (Path(spec["output_dir"]) / "stdout.json").write_text("tamper")
        with self.assertRaises(ValueError):
            workflow.proof(self.contract, "api", result["evidence_path"], self.load(spec, "after.json"), "gate.tests")

    def test_read_exclusions_are_bound_and_apply_to_both_captures(self):
        self.contract["read_excludes"] = {"api": ["secret"]}
        self.persist()
        (self.repo / "secret").mkdir()
        (self.repo / "secret" / "private.txt").write_text("private")
        spec, (code, _) = self.run_check()
        self.assertEqual(code, 0)
        self.assertEqual(spec["read_excludes"], ["secret"])
        for name in ("before.json", "after.json"):
            self.assertNotIn("secret/private.txt", self.load(spec, name)["files"])

    def declare_external_check(self, code):
        root = self.root / "store"
        root.mkdir(exist_ok=True)
        info = root.stat()
        path = root / "input.bin"
        path.write_bytes(b"declared bytes")
        small = self.root / "small.txt"
        small.write_text("local input")
        self.contract["external_stores"] = {"data": {"path": str(root), "device": info.st_dev, "inode": info.st_ino}}
        self.contract["required_gates"]["api"] = [{**self.entry("gate.tests", code(path)),
            "input_paths": [str(path), str(small)], "external_input_stores": {str(path): "data"}}]
        self.persist()
        return path

    def test_unknown_check_does_not_mark_work_started(self):
        with self.assertRaisesRegex(SystemExit, "Unknown or non-executable"):
            runner.run_group(str(self.path), self.contract, "api", self.scope, self.run_dir / "unknown",
                             "required_gates", {"missing"}, False)
        self.assertFalse((self.run_dir / "activity-started.json").exists())

    def test_invalid_autonomous_prerequisite_is_not_executed(self):
        marker = self.root / "must-not-run"
        self.contract["prerequisites"] = [{"id": "prereq.invalid", "repo": "api", "kind": "empirical",
            "verification": "fixture", "autonomous_check": True,
            "argv": [sys.executable, "-c", f"open({str(marker)!r}, 'w').write('ran')"]}]
        self.persist()
        result = subprocess.run([sys.executable, "-I", "-B", str(RUNNER_SCRIPT), "checks",
            "--contract", str(self.path), "--repo", "api", "--scope", self.scope,
            "--out-dir", str(self.run_dir / "invalid-prerequisite"), "--group", "preflight_checks"],
            capture_output=True, text=True)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("requires an empirical check and autonomy", result.stderr)
        self.assertFalse(marker.exists())

    def test_historical_static_argv_still_needs_static_assertion(self):
        self.contract["required_gates"]["api"][0]["kind"] = "static"
        self.persist()
        out = self.run_dir / "historical-static"
        with self.assertRaisesRegex(SystemExit, "Missing static assertion"):
            runner.run_group(str(self.path), self.contract, "api", self.scope, out,
                             "required_gates", set(), False)
        self.assertEqual("0", (out / "gate.tests.exit").read_text().strip())
        self.assertFalse((out / "gate.tests-record.json").exists())

    def test_empirical_only_preflight_does_not_execute_static_argv(self):
        marker = self.root / "must-not-run"
        static = {"id": "env.static", "kind": "static", "verification": "inspect configuration",
                  "argv": [sys.executable, "-c", f"open({str(marker)!r}, 'w').write('ran')"]}
        self.contract["preflight_checks"]["api"].append(static)
        self.persist()
        result = subprocess.run([sys.executable, "-I", "-B", str(RUNNER_SCRIPT), "checks",
            "--contract", str(self.path), "--repo", "api", "--scope", self.scope,
            "--out-dir", str(self.run_dir / "mixed-preflight"), "--group", "preflight_checks",
            "--empirical-only", "--format", "json"], capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        summary = json.loads(result.stdout)
        self.assertEqual("incomplete", summary["status"])
        self.assertEqual("passed", summary["repos"]["api"]["checks"]["env.tests"]["status"])
        self.assertEqual("unsupported", summary["repos"]["api"]["checks"]["env.static"]["status"])
        self.assertFalse(marker.exists())

    def test_runner_refuses_output_inside_another_run(self):
        other = self.root / "plans/.fix-runs/other"
        other.mkdir(parents=True)
        (other / "setup-replacement.json").write_text("{}")
        with self.assertRaisesRegex(SystemExit, "different run"):
            runner.run_group(str(self.path), self.contract, "api", self.scope, other / "injected",
                             "preflight_checks", set(), False)
        self.assertFalse((other / "injected").exists())

    def test_runner_refuses_output_directory_swapped_to_another_run(self):
        other = self.root / "plans/.fix-runs/other"
        other.mkdir(parents=True)
        (other / "setup-replacement.json").write_text("{}")
        output = self.run_dir / "safe"
        output.mkdir()
        original_mark = workflow.mark_work_started

        def swap(contract_path, repo):
            original_mark(contract_path, repo)
            output.rename(self.run_dir / "moved")
            output.symlink_to(other, target_is_directory=True)

        with mock.patch.object(runner, "workflow_module", return_value=workflow), \
             mock.patch.object(workflow, "mark_work_started", side_effect=swap):
            with self.assertRaises((ValueError, OSError)):
                runner.run_group(str(self.path), self.contract, "api", self.scope, output,
                                 "required_gates", set(), False)
        self.assertFalse((other / "capture-scope.json").exists())

    def test_evidence_reader_refuses_swapped_excluded_output(self):
        private = self.repo / "private"
        private.mkdir()
        (private / "gate.tests-input.json").write_text("{")
        self.contract["read_excludes"] = {"api": ["private"]}
        self.persist()
        output = self.run_dir / "group"
        original_run = runner.run

        def swap(argv, **kwargs):
            if "record-evidence" in argv:
                output.rename(self.run_dir / "moved")
                output.symlink_to(private, target_is_directory=True)
            return original_run(argv, **kwargs)

        with mock.patch.object(runner, "run", side_effect=swap):
            with self.assertRaisesRegex(SystemExit, "read_excludes"):
                runner.run_group(str(self.path), self.contract, "api", self.scope, output,
                                 "required_gates", set(), False)
        self.assertFalse((private / "gate.tests-record.json").exists())

    def test_runner_isolates_check_ids_that_are_not_safe_file_names(self):
        identifiers = ["../escape", str(self.root / "absolute"), "nested/check", "x" * 200]
        self.contract["required_gates"]["api"] = [self.entry(identifier) for identifier in identifiers]
        self.persist()
        out = self.run_dir / "group"
        results = runner.run_group(str(self.path), self.contract, "api", self.scope, out,
                                   "required_gates", set(), False)
        self.assertEqual(set(results), set(identifiers))
        for identifier in identifiers:
            path = workflow.check_paths.artifact(out, identifier, "-record.json")
            self.assertTrue(path.is_relative_to(out))
            record = state.load(path)
            self.assertEqual(record["criterion_id"], identifier)
            workflow.proof(self.contract, "api", str(path), state.load(record["after_manifest"]),
                           identifier, "orchestrator")
        self.assertFalse((self.run_dir / "escape-record.json").exists())
        self.assertFalse((self.root / "absolute-record.json").exists())

    def test_external_input_evidence_is_sealed_by_both_orchestrator_runners(self):
        self.contract["telemetry_policy"]["local_input_binding_required"] = True
        path = self.declare_external_check(lambda file: f"assert open({str(file)!r}, 'rb').read() == b'declared bytes'")
        spec, (code, result) = self.run_check()
        self.assertEqual(0, code)
        out = self.run_dir / "group"
        results = runner.run_group(str(self.path), self.contract, "api", self.scope, out, "required_gates", set(), False)
        self.assertEqual(0, results["gate.tests"][0])
        value = workflow.contract(self.path)
        for evidence_path in (result["evidence_path"], str(out / "gate.tests-record.json")):
            with self.subTest(evidence=evidence_path):
                record = state.load(evidence_path)
                self.assertIn("local_input_binding", record)
                binding = record["input_bindings"]
                before, after = [state.load(binding[key]["path"]) for key in ("before", "after")]
                self.assertEqual(before["inputs"], after["inputs"])
                self.assertEqual(workflow.sha(path), before["inputs"][0]["sha256"])
                self.assertTrue(all(ref["path"] in record["artifact_hashes"] for ref in binding.values()))
                self.assertEqual(1, len(list(Path(binding["before"]["path"]).parent.glob("*.input"))))
                final = state.load(record["after_manifest"])
                workflow.proof(value, "api", evidence_path, final, "gate.tests", "orchestrator")
                with self.assertRaisesRegex(ValueError, "input bindings"):
                    workflow.prepare_evidence_record(self.path, "api", {k: v for k, v in record.items()
                                                                        if k != "input_bindings"})
                forged = copy.deepcopy(record)
                forged["input_bindings"]["after"] = binding["before"]
                with self.assertRaisesRegex(ValueError, "bindings differ"):
                    workflow.prepare_evidence_record(self.path, "api", forged)
        self.assertEqual(workflow.sha(path), self.load(spec, "inputs/external-before.json")["inputs"][0]["sha256"])
        path.write_bytes(b"updated bytes")
        record = state.load(result["evidence_path"])
        with self.assertRaisesRegex(ValueError, "input is stale"):
            workflow.proof(value, "api", result["evidence_path"], state.load(record["after_manifest"]), "gate.tests")
        workflow.proof(value, "api", result["evidence_path"], state.load(record["after_manifest"]), "gate.tests",
                       historical_seals=record["artifact_hashes"])

    def test_shell_check_binds_external_and_local_inputs(self):
        self.contract["telemetry_policy"]["local_input_binding_required"] = True
        external = self.declare_external_check(lambda file: f"assert open({str(file)!r}, 'rb').read() == b'declared bytes'")
        check = self.contract["required_gates"]["api"][0]
        check["command"] = __import__("shlex").join(check.pop("argv"))
        self.persist()
        value = workflow.contract(self.path)
        out = self.run_dir / "shell-inputs"
        result = runner.run_group(str(self.path), value, "api", self.scope, out, "required_gates", set(), False)
        self.assertEqual(0, result["gate.tests"][0])
        record_path = out / "gate.tests-record.json"
        record = state.load(record_path)
        self.assertEqual(check["command"], record["command"])
        self.assertIn("local_input_binding", record)
        self.assertIn("input_bindings", record)
        workflow.proof(value, "api", str(record_path), state.load(record["after_manifest"]), "gate.tests", "orchestrator")
        external.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "input is stale"):
            workflow.proof(value, "api", str(record_path), state.load(record["after_manifest"]), "gate.tests")

    def test_local_check_input_is_bound_by_both_runners_and_rechecked(self):
        dependency = self.root / "shared-output.txt"
        dependency.write_text("original\n")
        self.contract["telemetry_policy"]["local_input_binding_required"] = True
        self.contract["required_gates"]["api"][0]["input_paths"] = [str(dependency)]
        self.persist()
        spec, (code, result) = self.run_check()
        self.assertEqual(0, code)
        out = self.run_dir / "group"
        results = runner.run_group(str(self.path), self.contract, "api", self.scope, out, "required_gates", set(), False)
        self.assertEqual(0, results["gate.tests"][0])
        value = workflow.contract(self.path)
        paths = (result["evidence_path"], str(out / "gate.tests-record.json"))
        self.assertTrue(workflow.has_bound_gates(value, "api"))
        self.assertFalse(workflow.has_bound_pre_review(value, "api"))
        event = {"gate_evidence_paths": [paths[1]], "artifact_hashes": {paths[1]: workflow.sha(paths[1])}}
        self.assertEqual("verified", workflow.check_input_status(value, "api", event)[0]["status"])
        for path in paths:
            record = state.load(path)
            self.assertIn("local_input_binding", record)
            workflow.proof(value, "api", path, state.load(record["after_manifest"]), "gate.tests", "orchestrator")
            with self.assertRaises(ValueError):
                workflow.prepare_evidence_record(self.path, "api", {key: item for key, item in record.items()
                                                                    if key != "local_input_binding"})
        dependency.write_text("changed\n")
        self.assertEqual("stale", workflow.check_input_status(value, "api", event)[0]["status"])
        for path in paths:
            record = state.load(path)
            with self.assertRaisesRegex(ValueError, "input changed"):
                workflow.proof(value, "api", path, state.load(record["after_manifest"]), "gate.tests", "orchestrator")
            workflow.proof(value, "api", path, state.load(record["after_manifest"]), "gate.tests", "orchestrator",
                           historical_seals=record["artifact_hashes"])

    def test_local_pre_review_input_is_rechecked_before_review(self):
        dependency = self.root / "shared-output.txt"
        dependency.write_text("original\n")
        self.contract["telemetry_policy"]["local_input_binding_required"] = True
        self.contract["pre_review_checks"]["api"][0]["input_paths"] = [str(dependency)]
        self.persist()
        out = self.run_dir / "pre-review"
        runner.run_group(str(self.path), self.contract, "api", self.scope, out, "pre_review_checks", set(), False)
        path = str(out / "early.tests-record.json")
        record = state.load(path)
        value = workflow.contract(self.path)
        event = {"pre_review_evidence_paths": [path]}
        self.assertTrue(workflow.has_bound_pre_review(value, "api"))
        workflow.recheck_pre_review(value, "api", event, state.load(record["after_manifest"]), None)
        dependency.write_text("changed\n")
        with self.assertRaisesRegex(ValueError, "input changed"):
            workflow.recheck_pre_review(value, "api", event, state.load(record["after_manifest"]), None)

    def test_external_input_mutation_keeps_diagnostics_and_refuses_evidence(self):
        self.declare_external_check(lambda file: f"open({str(file)!r}, 'wb').write(b'changed bytes')")
        spec, (code, result) = self.run_check()
        self.assertEqual((3, 0, None), (code, result["child_returncode"], result["evidence_path"]))
        self.assertNotEqual(self.load(spec, "inputs/external-before.json")["inputs"],
                            self.load(spec, "inputs/external-after.json")["inputs"])
        out = self.run_dir / "group"
        self.declare_external_check(lambda file: f"open({str(file)!r}, 'wb').write(b'changed bytes')")
        with self.assertRaisesRegex(ValueError, "input changed during execution"):
            runner.run_group(str(self.path), self.contract, "api", self.scope, out, "required_gates", set(), False)
        self.assertEqual("0\n", (out / "gate.tests.exit").read_text())
        self.assertFalse((out / "gate.tests-record.json").exists())

    def test_failed_child_is_not_cli_exit_code(self):
        self.setup_code("import sys; sys.exit(17)")
        spec, (code, result) = self.run_check()
        self.assertEqual(code, 1)
        self.assertEqual(result["child_returncode"], 17)
        self.assertEqual(self.load(spec, "evidence.json")["exit_code"], 17)
        end = state.load(self.run_dir / "telemetry" / (spec["phase_id"] + "-end.json"))
        self.assertEqual((end["status"], end["end_reason"]), ("failed", "done"))

    def test_signal_returncode(self):
        self.setup_code("import os,signal; os.kill(os.getpid(),signal.SIGTERM)")
        spec, (code, result) = self.run_check()
        self.assertEqual(code, 1)
        self.assertEqual(result["child_returncode"], -signal.SIGTERM)
        self.assertEqual(self.load(spec, "evidence.json")["exit_code"], -signal.SIGTERM)

    def test_all_groups(self):
        for group, check_id in (("preflight_checks", "env.tests"), ("pre_review_checks", "early.tests")):
            with self.subTest(group=group):
                spec, (code, _) = self.run_check(group=group, check_id=check_id, attempt=group)
                self.assertEqual(code, 0)
                end = state.load(self.run_dir / "telemetry" / (spec["phase_id"] + "-end.json"))
                self.assertEqual(end["phase"], checks.GROUPS[group])

    def test_gates_writes_phase_telemetry_and_reports_failure(self):
        self.contract["required_gates"]["api"] = [
            self.entry("gate.pass", "print('ok')"),
            self.entry("gate.fail", "import sys; sys.exit(23)"),
        ]
        self.persist()
        out_dir = self.run_dir / "gates-output"
        results, status = runner.gates(str(self.path), "api", self.scope, str(out_dir), "gates-1")
        self.assertEqual("failed", status)
        self.assertEqual(0, results["gate.pass"][0])
        self.assertEqual(23, results["gate.fail"][0])
        start = state.load(self.run_dir / "telemetry/gates-1-start.json")
        end = state.load(self.run_dir / "telemetry/gates-1-end.json")
        self.assertEqual(("phase-start", "gates", "api"), (start["event"], start["phase"], start["repo"]))
        self.assertEqual(("phase-end", "failed", "done"), (end["event"], end["status"], end["end_reason"]))
        self.assertEqual(workflow.sha(str(self.run_dir / "telemetry/gates-1-start.json")),
                         end["start_sha256"])

    def test_gate_records_actual_exit_when_child_output_is_not_decodable(self):
        self.setup_code("import os,sys; os.write(1,b'out\\xff\\n'); os.write(2,b'err\\xfe\\n'); sys.exit(19)")
        out = self.run_dir / "binary-output"
        results, status = runner.gates(str(self.path), "api", self.scope, str(out), "binary-output")
        self.assertEqual("failed", status)
        self.assertEqual(19, results["gate.tests"][0])
        record = state.load(out / "gate.tests-record.json")
        self.assertEqual(("failed", 19), (record["status"], record["exit_code"]))
        log = (out / "gate.tests.log").read_text(encoding="utf-8")
        self.assertIn("out", log)
        self.assertIn("err", log)
        self.assertIn("\ufffd", log)

    def test_gates_cli_reports_all_required_checks(self):
        legacy = {"id": "gate.legacy", "kind": "empirical", "command": "printf 'shell output\\n' | cat", "verification": "exit zero"}
        argv = [self.entry("gate.one"), self.entry("gate.two")]
        cases = [
            ("command", [legacy], [], 0, "passed", ["passed"], "1/1 required"),
            ("mixed", [argv[0], legacy], [], 0, "passed", ["passed", "passed"], "2/2 required"),
            ("full", argv, [], 0, "passed", ["passed", "passed"], "2/2 required"),
            ("partial", argv, ["--ids", "gate.one"], 0, "blocked", ["passed", "not-selected"], "1/2 required"),
            ("explicit-command", [legacy], ["--ids", "gate.legacy"], 0, "passed", ["passed"], "1/1 required"),
            ("static", [{"id": "gate.static", "kind": "static", "verification": "inspect"}],
             [], 1, "blocked", ["unsupported"], "0/1 required"),
        ]
        for name, entries, extra, code, phase, statuses, summary in cases:
            with self.subTest(name=name):
                self.contract["required_gates"]["api"] = entries
                self.persist()
                out = self.run_dir / name
                result = subprocess.run([sys.executable, "-I", "-B", str(RUNNER_SCRIPT), "gates",
                    "--contract", str(self.path), "--repo", "api", "--scope", self.scope,
                    "--out-dir", str(out), "--phase-id", name, *extra], capture_output=True, text=True)
                self.assertEqual(code, result.returncode, result.stderr)
                self.assertIn(summary, result.stdout)
                end = state.load(self.run_dir / f"telemetry/{name}-end.json")
                self.assertEqual(phase, end["status"])
                self.assertEqual("done", end["end_reason"])
                self.assertEqual(statuses, [end["gate_results"][c["id"]]["status"] for c in entries])
                self.assertEqual(workflow.sha(str(self.run_dir / f"telemetry/{name}-start.json")), end["start_sha256"])
                for entry, expected in zip(entries, statuses):
                    recorded = end["gate_results"][entry["id"]]
                    self.assertEqual(expected != "not-selected", recorded["selected"])
                    self.assertEqual(0 if expected == "passed" else None, recorded["exit_code"])
                    self.assertEqual(expected == "passed", (out / f"{entry['id']}-record.json").exists())
                    if expected == "unsupported":
                        self.assertIn("record-evidence", recorded["action"])
                        self.assertIn(entry["id"] + ": unsupported", result.stdout)
                if legacy in entries:
                    evidence = state.load(out / "gate.legacy-record.json")
                    self.assertEqual(legacy["command"], evidence["command"])
                    self.assertIn("shell output", (out / "gate.legacy.log").read_text())

    def test_json_gates_reports_partial_phase_and_artifact_hashes(self):
        self.contract["required_gates"]["api"] = [self.entry("gate.one"), self.entry("gate.two")]
        self.persist()
        result = subprocess.run([sys.executable, "-I", "-B", str(RUNNER_SCRIPT), "gates",
            "--contract", str(self.path), "--repo", "api", "--scope", self.scope,
            "--out-dir", str(self.run_dir / "json-gates"), "--phase-id", "json-gates",
            "--ids", "gate.one", "--format", "json"], capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(("incomplete", 0), (data["status"], data["exit_code"]))
        repo = data["repos"]["api"]
        self.assertEqual("blocked", repo["phase_status"])
        self.assertEqual("not-selected", repo["checks"]["gate.two"]["status"])
        check = repo["checks"]["gate.one"]
        self.assertEqual(("passed", 0), (check["status"], check["exit_code"]))
        for field in ("log", "evidence"):
            self.assertEqual(workflow.sha(check[field]["path"]), check[field]["sha256"])
        evidence = json.loads(Path(check["evidence"]["path"]).read_text())
        self.assertEqual(check["log"]["sha256"], evidence["artifact_hashes"][check["log"]["path"]])

    def test_json_gates_reports_evidence_refusal(self):
        out = self.run_dir / "json-refused"
        out.mkdir()
        (out / "gate.tests-record.json").write_text("existing\n")
        result = subprocess.run([sys.executable, "-I", "-B", str(RUNNER_SCRIPT), "gates",
            "--contract", str(self.path), "--repo", "api", "--scope", self.scope,
            "--out-dir", str(out), "--phase-id", "json-refused", "--format", "json"],
            capture_output=True, text=True)
        self.assertNotEqual(0, result.returncode)
        data = json.loads(result.stdout)
        repo = data["repos"]["api"]
        self.assertEqual("blocked", repo["phase_status"])
        check = repo["checks"]["gate.tests"]
        self.assertEqual(("unverified", 0), (check["status"], check["exit_code"]))
        self.assertIn("record-evidence refused", check["reason"])
        self.assertNotIn("evidence", check)

    def test_json_gates_blocks_if_log_hash_differs_from_evidence(self):
        out = self.run_dir / "json-race"
        original_run = runner.run

        def alter_record(argv, **kwargs):
            result = original_run(argv, **kwargs)
            if "record-evidence" in argv and result.returncode == 0:
                path = out / "gate.tests-record.json"
                record = json.loads(path.read_text())
                record["artifact_hashes"][str(out / "gate.tests.log")] = "0" * 64
                path.write_text(json.dumps(record))
            return result

        summary = {}
        with mock.patch.object(runner, "run", side_effect=alter_record):
            with self.assertRaisesRegex(ValueError, "log changed while recording evidence"):
                runner.gates(str(self.path), "api", self.scope, str(out), "json-race", summary=summary)
        self.assertEqual("blocked", summary["phase_status"])
        self.assertEqual("unverified", summary["checks"]["gate.tests"]["status"])
        self.assertEqual("blocked", state.load(self.run_dir / "telemetry/json-race-end.json")["status"])

    def test_json_checks_reports_unsupported_action(self):
        self.contract["preflight_checks"]["api"].append(
            {"id": "env.manual", "kind": "static", "verification": "inspect"})
        self.persist()
        result = subprocess.run([sys.executable, "-I", "-B", str(RUNNER_SCRIPT), "checks",
            "--contract", str(self.path), "--repo", "api", "--scope", self.scope,
            "--out-dir", str(self.run_dir / "json-checks"), "--group", "preflight_checks",
            "--format", "json"], capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(("incomplete", 0), (data["status"], data["exit_code"]))
        entries = data["repos"]["api"]["checks"]
        self.assertEqual("passed", entries["env.tests"]["status"])
        self.assertEqual("unsupported", entries["env.manual"]["status"])
        self.assertIn("record-evidence", entries["env.manual"]["action"])

    def test_json_batch_gates_keeps_each_repo_result(self):
        self.add_gates_repo("web", "raise SystemExit(19)")
        scopes = self.run_dir / "scopes"
        scopes.mkdir()
        for repo in ("api", "web"):
            (scopes / f"{repo}-scope.json").write_text(json.dumps(["source.txt"]))
        result = subprocess.run([sys.executable, "-I", "-B", str(RUNNER_SCRIPT), "gates",
            "--contract", str(self.path), "--all-repos", "--scope-dir", str(scopes),
            "--out-dir", str(self.run_dir / "json-batch"), "--format", "json"],
            capture_output=True, text=True)
        self.assertEqual(1, result.returncode, result.stderr)
        repos = json.loads(result.stdout)["repos"]
        self.assertEqual("passed", repos["api"]["phase_status"])
        self.assertEqual("failed", repos["web"]["phase_status"])
        self.assertEqual(19, repos["web"]["checks"]["required_gates-web"]["exit_code"])

    def add_gates_repo(self, name, code):
        other = self.root / name
        other.mkdir()
        (other / "source.txt").write_text("before\n")
        self.contract["repos"].append(name)
        self.contract["repo_paths"][name] = str(other)
        for group in ("required_gates", "pre_review_checks", "preflight_checks"):
            self.contract[group][name] = [self.entry(f"{group}-{name}", code)]
        self.contract["required_passes"][name] = ["logic"]
        self.persist()

    def test_gates_stop_on_fail_reports_unrun_checks(self):
        self.contract["required_gates"]["api"] = [self.entry("gate.fail", "raise SystemExit(23)"),
                                                    self.entry("gate.later")]
        self.persist()
        result = subprocess.run([sys.executable, "-I", "-B", str(RUNNER_SCRIPT), "gates",
            "--contract", str(self.path), "--repo", "api", "--scope", self.scope,
            "--out-dir", str(self.run_dir / "stop"), "--phase-id", "stop", "--stop-on-fail"],
            capture_output=True, text=True)
        self.assertEqual(1, result.returncode)
        end = state.load(self.run_dir / "telemetry/stop-end.json")
        self.assertEqual("failed", end["status"])
        self.assertEqual("not-run", end["gate_results"]["gate.later"]["status"])
        self.assertEqual("stopped after a failed check", end["gate_results"]["gate.later"]["reason"])
        self.assertIn("gate.later: not-run", result.stdout)

    def test_gates_cli_rejects_unknown_id_before_starting_phase(self):
        result = subprocess.run([sys.executable, "-I", "-B", str(RUNNER_SCRIPT), "gates",
            "--contract", str(self.path), "--repo", "api", "--scope", self.scope,
            "--out-dir", str(self.run_dir / "unknown-gate"), "--phase-id", "unknown-gate",
            "--ids", "missing"], capture_output=True, text=True)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("Unknown check id requested", result.stderr)
        self.assertFalse((self.run_dir / "telemetry/unknown-gate-start.json").exists())

    def test_gates_cli_preserves_exit_when_evidence_recording_is_refused(self):
        out = self.run_dir / "refused"
        out.mkdir()
        existing = out / "gate.tests-record.json"
        existing.write_text("existing evidence\n")
        result = subprocess.run([sys.executable, "-I", "-B", str(RUNNER_SCRIPT), "gates",
            "--contract", str(self.path), "--repo", "api", "--scope", self.scope,
            "--out-dir", str(out), "--phase-id", "refused"], capture_output=True, text=True)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("record-evidence refused", result.stderr)
        self.assertIn("gate.tests: unverified exit=0", result.stdout)
        self.assertEqual("existing evidence\n", existing.read_text())
        self.assertEqual("0\n", (out / "gate.tests.exit").read_text())
        start = self.run_dir / "telemetry/refused-start.json"
        end = state.load(self.run_dir / "telemetry/refused-end.json")
        self.assertEqual(("blocked", "unknown"), (end["status"], end["end_reason"]))
        self.assertEqual(workflow.sha(str(start)), end["start_sha256"])
        gate = end["gate_results"]["gate.tests"]
        self.assertEqual((True, "unverified", 0), (gate["selected"], gate["status"], gate["exit_code"]))
        self.assertIn("evidence recording did not complete", gate["reason"])

    def test_batch_partial_selection_reports_blocked_phases(self):
        self.add_gates_repo("web", "pass")
        for repo in ("api", "web"):
            self.contract["required_gates"][repo] = [self.entry("gate.one"), self.entry("gate.two")]
        self.persist()
        inputs = self.run_dir / "inputs"
        self.write_scope_files(inputs)
        result = subprocess.run([sys.executable, "-I", "-B", str(RUNNER_SCRIPT), "gates",
            "--contract", str(self.path), "--all-repos", "--scope-dir", str(inputs),
            "--out-dir", str(self.run_dir / "batch"), "--ids", "gate.one", "--stop-on-fail"],
            capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        for repo in ("api", "web"):
            self.assertIn(f"gates {repo}: selected checks passed; phase blocked", result.stdout)
            self.assertEqual("blocked", state.load(self.run_dir / f"telemetry/{repo}-gates-1-end.json")["status"])
        self.assertIn("selected checks passed in 2/2 repos", result.stdout)

    def test_required_checks_cli_accounts_for_all_ids(self):
        legacy = {"id": "gate.legacy", "kind": "empirical", "command": "false", "verification": "exit zero"}
        static = {"id": "gate.static", "kind": "static", "verification": "inspect"}
        cases = [
            ("command", [legacy], [], 1, ["gate.legacy: failed"]),
            ("mixed", [self.entry("gate.one"), legacy], [], 1, ["gate.one: passed", "gate.legacy: failed"]),
            ("full", [self.entry("gate.one"), self.entry("gate.two")], [], 0, ["gate.one: passed", "gate.two: passed"]),
            ("subset", [self.entry("gate.one"), self.entry("gate.two")], ["--ids", "gate.one"], 0,
             ["gate.one: passed", "gate.two: not-selected"]),
            ("static", [static], [], 1, ["gate.static: unsupported", "inspection independently"]),
            ("stop", [self.entry("gate.fail", "raise SystemExit(23)"), self.entry("gate.later")],
             ["--stop-on-fail"], 1, ["gate.fail: failed", "gate.later: not-run"]),
        ]
        for name, entries, extra, code, expected in cases:
            with self.subTest(name=name):
                self.contract["required_gates"]["api"] = entries
                self.persist()
                out = self.run_dir / ("checks-" + name)
                result = subprocess.run([sys.executable, "-I", "-B", str(RUNNER_SCRIPT), "checks",
                    "--contract", str(self.path), "--repo", "api", "--scope", self.scope,
                    "--out-dir", str(out), "--group", "required_gates", *extra], capture_output=True, text=True)
                self.assertEqual(code, result.returncode, result.stderr)
                for text in expected:
                    self.assertIn(text, result.stdout)
                if name in {"command", "mixed"}:
                    record = state.load(out / "gate.legacy-record.json")
                    self.assertEqual(("false", 1, "failed"), (record["command"], record["exit_code"], record["status"]))
                if name == "mixed":
                    self.assertTrue((out / "gate.one-record.json").exists())

    def write_scope_files(self, directory):
        directory.mkdir(exist_ok=True)
        for repo in self.contract["repos"]:
            (directory / f"{repo}-scope.json").write_text(json.dumps(["source.txt"]))

    def test_gates_all_repos_records_both_repos_and_failure(self):
        self.add_gates_repo("web", "import sys; sys.exit(23)")
        inputs = self.run_dir / "inputs"
        self.write_scope_files(inputs)
        out_dir = self.run_dir / "gates-all-output"
        results, status = runner.gates_all_repos(str(self.path), None, str(inputs), str(out_dir))
        self.assertEqual("failed", status)
        self.assertEqual({"api": "passed", "web": "failed"}, results)
        for repo in ("api", "web"):
            start = state.load(self.run_dir / f"telemetry/{repo}-gates-1-start.json")
            end = state.load(self.run_dir / f"telemetry/{repo}-gates-1-end.json")
            self.assertEqual((repo, "phase-start"), (start["repo"], start["event"]))
            self.assertEqual((repo, "phase-end"), (end["repo"], end["event"]))
            self.assertEqual(workflow.sha(str(self.run_dir / f"telemetry/{repo}-gates-1-start.json")),
                             end["start_sha256"])

    def test_gates_repos_cli_exit_code(self):
        self.add_gates_repo("web", "import sys; sys.exit(23)")
        inputs = self.run_dir / "inputs"
        self.write_scope_files(inputs)
        command = ["python3", "-I", "-B", str(RUNNER_SCRIPT), "gates", "--contract", str(self.path),
                   "--all-repos", "--scope-dir", str(inputs),
                   "--out-dir", str(self.run_dir / "cli-all-out")]
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(1, result.returncode)
        self.assertIn("gates web: failed", result.stdout)
        self.assertIn("gates api: passed", result.stdout)

    def test_bad_selection(self):
        for kwargs in ({"repo": "unknown"}, {"group": "criteria"}, {"check_id": "unknown"}, {"attempt": "../escape"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.describe(**kwargs)

    def test_legacy_and_static_rejected_but_contract_stays_valid(self):
        original = copy.deepcopy(self.contract)
        for replacement in ({"id": "gate.tests", "kind": "static", "verification": "inspection"},
                            {"id": "gate.tests", "kind": "empirical", "command": "true", "verification": "test"}):
            self.contract = copy.deepcopy(original)
            self.contract["required_gates"]["api"][0] = replacement
            self.persist()
            workflow.contract(self.path)
            with self.assertRaises(ValueError):
                self.describe()
        self.contract = original
        del self.contract["required_gates"]["api"][0]["execution"]
        self.persist()
        workflow.contract(self.path)
        with self.assertRaises(ValueError):
            self.describe()

    def test_timeout_validation(self):
        for value in (True, False, 0, -1, 1.5, "5", 86401):
            with self.subTest(value=value):
                self.contract["required_gates"]["api"][0]["execution"]["timeout_seconds"] = value
                self.persist()
                with self.assertRaises(ValueError):
                    self.describe()

    def test_cwd_escape_and_missing(self):
        (self.repo / "outside").symlink_to(self.root, target_is_directory=True)
        for value in ("../", str(self.root), "outside", "missing"):
            self.contract["required_gates"]["api"][0]["execution"]["cwd"] = value
            self.persist()
            with self.subTest(value=value), self.assertRaises((ValueError, FileNotFoundError)):
                self.describe()

    def test_nul_rejected(self):
        self.contract["required_gates"]["api"][0]["argv"].append("a\0b")
        self.persist()
        with self.assertRaises(ValueError):
            self.describe()

    def test_argv_is_literal(self):
        arguments = ["two words", "'quotes'", "$HOME", "*.txt", "|", ";"]
        self.setup_code("import json,sys; print(json.dumps(sys.argv[1:]))")
        self.contract["required_gates"]["api"][0]["argv"].extend(arguments)
        self.persist()
        spec, (code, _) = self.run_check(output_policy="redact")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(self.load(spec, "stdout.json")["text"]), arguments)

    def test_digest_and_contract_drift_no_spawn(self):
        spec = self.describe()
        with mock.patch.object(checks, "execute") as execute:
            with self.assertRaises(ValueError):
                checks.run(spec, "wrong")
            self.contract["required_gates"]["api"][0]["execution"]["timeout_seconds"] = 6
            self.persist()
            with self.assertRaises(ValueError):
                checks.run(spec, spec["spec_digest"])
            execute.assert_not_called()
        self.assertFalse(Path(spec["output_dir"]).exists())

    def test_collision_before_spawn(self):
        spec = self.describe()
        Path(spec["output_dir"]).mkdir(parents=True)
        with mock.patch.object(checks, "execute") as execute, self.assertRaises(FileExistsError):
            checks.run(spec, spec["spec_digest"])
        execute.assert_not_called()

    def test_mutation_never_produces_evidence(self):
        for exit_code in (0, 7):
            self.setup_code(f"from pathlib import Path; Path('source.txt').write_text('changed-{exit_code}'); raise SystemExit({exit_code})")
            spec, (code, result) = self.run_check(attempt=f"mutate-{exit_code}")
            self.assertEqual(code, 3)
            self.assertEqual(result["outcome"], "source-changed")
            self.assertEqual(result["child_returncode"], exit_code)
            self.assertFalse((Path(spec["output_dir"]) / "evidence.json").exists())
            self.assertEqual((self.repo / "source.txt").read_text(), f"changed-{exit_code}")

    def test_capture_failure_no_spawn(self):
        spec = self.describe()
        with mock.patch.object(state, "capture", side_effect=ValueError("secret")), mock.patch.object(checks, "execute") as execute:
            code, result = checks.run(spec, spec["spec_digest"])
        self.assertEqual(code, 3)
        self.assertEqual(result["outcome"], "capture-error")
        execute.assert_not_called()
        self.assertNotIn("secret", json.dumps(result))

    def test_publication_error_is_not_passed(self):
        spec = self.describe()
        with mock.patch.object(workflow, "record_evidence", side_effect=OSError("secret")):
            code, result = checks.run(spec, spec["spec_digest"])
        self.assertEqual(code, 3)
        self.assertEqual(result["runner_exit_code"], 3)
        end = state.load(self.run_dir / "telemetry" / (spec["phase_id"] + "-end.json"))
        self.assertEqual(end["status"], "blocked")

    def test_suppression_default(self):
        self.setup_code("print('arbitrary-sensitive-value')")
        spec, (code, _) = self.run_check()
        self.assertEqual(code, 0)
        stream = self.load(spec, "stdout.json")
        self.assertTrue(stream["suppressed"])
        self.assertGreater(stream["bytes_seen"], 0)
        self.assertEqual(stream["text"], "")
        self.assertFalse(list(Path(spec["output_dir"]).glob("*.log")))

    def test_flood_both_streams(self):
        self.setup_code("import os; [(os.write(1,b'x'*8192),os.write(2,b'y'*8192)) for _ in range(64)]")
        spec, (code, _) = self.run_check(output_policy="redact")
        self.assertEqual(code, 0)
        for name in ("stdout", "stderr"):
            stream = self.load(spec, name + ".json")
            self.assertTrue(stream["truncated"])
            self.assertEqual(stream["bytes_seen"], 524288)
            self.assertLessEqual(len(stream["text"]), checks.LIMIT)

    def test_redaction_controls_and_binary(self):
        raw = b'\x1b[31mpassword=abc token=def Bearer ghi mysql://user:pwd@host\x00\xff\n'
        text = checks.sanitize(raw)
        for secret in ("abc", "def", "ghi", "user:pwd", "\x1b", "\x00"):
            self.assertNotIn(secret, text)
        self.assertIn("REDACTED", text)
        self.assertEqual(checks.sanitize(b"secret-cut-line", truncated=True), "")

    def test_timeout_kills_term_resistant_child(self):
        self.setup_code("import signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); time.sleep(30)")
        self.contract["required_gates"]["api"][0]["execution"]["timeout_seconds"] = 1
        self.persist()
        spec, (code, result) = self.run_check()
        self.assertEqual(code, 3)
        self.assertEqual(result["outcome"], "timeout")
        self.assertEqual(result["child_returncode"], -signal.SIGKILL)
        self.assertFalse((Path(spec["output_dir"]) / "evidence.json").exists())
        end = state.load(self.run_dir / "telemetry" / (spec["phase_id"] + "-end.json"))
        self.assertEqual((end["status"], end["end_reason"]), ("interrupted", "timeout"))

    def test_cooperative_timeout_and_grandchild_pipes(self):
        self.setup_code("import subprocess,sys; subprocess.Popen([sys.executable,'-I','-B','-c','import time;time.sleep(30)'])")
        self.contract["required_gates"]["api"][0]["execution"]["timeout_seconds"] = 1
        self.persist()
        spec, (code, result) = self.run_check()
        self.assertEqual(code, 3)
        self.assertIn(result["outcome"], ("timeout", "cleanup-uncertain"), result)
        self.assertFalse((Path(spec["output_dir"]) / "evidence.json").exists())

    def test_cleanup_uncertain_no_evidence(self):
        spec = self.describe()
        fake = {"outcome": "cleanup-uncertain", "child_returncode": 0, "cleanup": "uncertain"}
        with mock.patch.object(checks, "execute", return_value=(fake, {})):
            code, result = checks.run(spec, spec["spec_digest"])
        self.assertEqual(code, 3)
        self.assertIsNone(result["evidence_path"])

    def test_stale_source_and_spoofed_claims_rejected(self):
        spec, (_, result) = self.run_check()
        after = self.load(spec, "after.json")
        for key, replacement in (("command", "other"), ("producer", "implementer"), ("claims", [{"id": "wrong", "assertion": "fake"}])):
            evidence = self.load(spec, "evidence.json")
            evidence[key] = replacement
            path = self.save("spoof-" + key + ".json", evidence)
            with self.subTest(key=key), self.assertRaises(ValueError):
                workflow.proof(self.contract, "api", path, after, "gate.tests", "orchestrator")
        (self.repo / "source.txt").write_text("later")
        with self.assertRaises(ValueError):
            workflow.proof(self.contract, "api", result["evidence_path"], state.capture(self.repo, ["source.txt"]), "gate.tests")

    def test_cli_describe_run(self):
        base = [sys.executable, "-I", "-B", str(SCRIPT)]
        flags = ["--contract", str(self.path), "--repo", "api", "--group", "required_gates",
                 "--check", "gate.tests", "--scope", self.scope, "--attempt", "cli",
                 "--environment", "fixture", "--data-scope", "synthetic"]
        described = subprocess.run([*base, "describe", *flags], check=True, capture_output=True, text=True)
        spec = json.loads(described.stdout)
        completed = subprocess.run([*base, "run", *flags, "--expected-digest", spec["spec_digest"]], capture_output=True, text=True)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(json.loads(completed.stdout)["outcome"], "completed")
        self.assertEqual(self.load(spec, "finalization-result.json")["runner_exit_code"], 0)
        self.assertEqual(self.load(spec, "execution-result.json")["child_returncode"], 0)

    def test_runner_handles_sigint_and_sigterm(self):
        for sig in (signal.SIGINT, signal.SIGTERM):
            self.setup_code(f"import os,signal,time; os.kill(os.getppid(),{int(sig)}); time.sleep(30)")
            spec, (code, result) = self.run_check(attempt=f"interrupt-{int(sig)}")
            self.assertEqual(code, 3)
            self.assertEqual(result["outcome"], "interrupted", result)
            self.assertEqual(result["interruption_signal"], int(sig))
            self.assertEqual(result["child_returncode"], -signal.SIGTERM)
            self.assertFalse((Path(spec["output_dir"]) / "evidence.json").exists())

    def test_process_group_permission_error_is_uncertain_not_crash(self):
        with mock.patch.object(checks.os, "killpg", side_effect=PermissionError):
            self.assertTrue(checks.group_alive(123))
            self.assertFalse(checks.signal_group(123, signal.SIGTERM))

    def test_execution_result_is_hash_sealed(self):
        spec, (_, result) = self.run_check()
        path = Path(spec["output_dir"]) / "execution-result.json"
        actual = state.load(path)
        actual["child_returncode"] = 99
        path.write_text(json.dumps(actual))
        with self.assertRaises(ValueError):
            workflow.proof(self.contract, "api", result["evidence_path"], self.load(spec, "after.json"), "gate.tests")

    def test_spawn_failure_is_unknown_not_synthetic_exit(self):
        spec = self.describe()
        with mock.patch.object(checks.subprocess, "Popen", side_effect=FileNotFoundError("secret")):
            code, result = checks.run(spec, spec["spec_digest"])
        self.assertEqual(code, 3)
        self.assertEqual(result["outcome"], "spawn-error")
        self.assertIsNone(result["child_returncode"])
        self.assertIsNone(result["evidence_path"])

    def test_after_capture_failure_preserves_child_result(self):
        spec = self.describe()
        capture = state.capture
        calls = []

        def broken_after(*args, **kwargs):
            calls.append(1)
            if len(calls) == 2:
                raise ValueError("capture failed")
            return capture(*args, **kwargs)

        with mock.patch.object(state, "capture", side_effect=broken_after):
            code, result = checks.run(spec, spec["spec_digest"])
        self.assertEqual(code, 3)
        self.assertEqual(result["outcome"], "capture-error")
        self.assertEqual(result["child_returncode"], 0)
        self.assertIsNone(result["evidence_path"])

    def test_telemetry_failure_cannot_return_success(self):
        spec = self.describe()
        phase = workflow.phase

        def broken_end(contract, request, output):
            if state.load(request)["event"] == "phase-end":
                raise OSError("disk error")
            return phase(contract, request, output)

        with mock.patch.object(workflow, "phase", side_effect=broken_end):
            code, result = checks.run(spec, spec["spec_digest"])
        self.assertEqual(code, 3)
        self.assertEqual(result["runner_exit_code"], 3)
        self.assertFalse((self.run_dir / "telemetry" / (spec["phase_id"] + "-end.json")).exists())
        self.assertEqual(self.load(spec, "finalization-result.json")["runner_exit_code"], 3)

    def test_varying_environment_and_metadata_rejected(self):
        self.contract["required_gates"]["api"][0]["environment"] = "declared-runtime"
        self.persist()
        with self.assertRaises(ValueError):
            self.describe(environment="other")
        spec = self.describe(environment="declared-runtime")
        self.assertEqual(spec["environment"], "declared-runtime")

    def test_executable_symlink_invocation_is_preserved(self):
        executable = self.root / "python-link"
        executable.symlink_to(sys.executable)
        self.contract["required_gates"]["api"][0]["argv"][0] = str(executable)
        self.persist()
        spec = self.describe()
        self.assertEqual(spec["resolved_argv"][0], str(executable))
        self.assertNotEqual(spec["resolved_argv"][0], str(executable.resolve()))

    def test_contract_change_during_execution_blocks_proof(self):
        self.setup_code(f"from pathlib import Path; p=Path({str(self.path)!r}); p.write_text(p.read_text()+' ')")
        spec, (code, result) = self.run_check()
        self.assertEqual(code, 3)
        self.assertEqual(result["child_returncode"], 0)
        self.assertFalse((Path(spec["output_dir"]) / "evidence.json").exists())

    def test_incomplete_attempt_is_never_reused(self):
        spec = self.describe()
        with mock.patch.object(checks, "execute", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                checks.run(spec, spec["spec_digest"])
        self.assertTrue((self.run_dir / "telemetry" / (spec["phase_id"] + "-start.json")).exists())
        self.assertFalse((self.run_dir / "telemetry" / (spec["phase_id"] + "-end.json")).exists())
        with mock.patch.object(checks, "execute") as execute, self.assertRaises(FileExistsError):
            checks.run(spec, spec["spec_digest"])
        execute.assert_not_called()

    def test_existing_pre_review_transition_consumes_runner_evidence(self):
        initial = self.save("initial.json", state.capture(self.repo, ["source.txt"]))
        sequence = []

        def transition(status, **kwargs):
            request = self.save(f"request-{len(sequence)}.json", {
                "status": status, "source_manifest": initial, "scope_path": self.scope, **kwargs})
            output = self.run_dir / "api" / f"state-{len(sequence) + 1}.json"
            sequence.append(output)
            return workflow.transition(str(self.path), "api", request, str(output))

        transition("initialized")
        spec, (code, result) = self.run_check(group="preflight_checks", check_id="env.tests", attempt="preflight")
        self.assertEqual(code, 0)
        preflight = self.save("preflight.json", {"schema_version": 2, "run_id": "run-1", "repo": "api",
                              "status": "passed", "evidence_paths": [result["evidence_path"]]})
        transition("ready", preflight_path=preflight)
        spec, (code, result) = self.run_check(group="pre_review_checks", check_id="early.tests", attempt="early")
        self.assertEqual(code, 0)
        matrix = self.save("matrix.json", {"schema_version": 2, "run_id": "run-1", "repo": "api",
                           "criteria": [{"criterion_id": "fix.ac-1", "implementation": "fixture",
                                         "assertion": "acceptance not exercised here", "status": "unverified",
                                         "reason": "only test runner mechanics", "evidence_paths": []}]})
        transition("implemented", matrix_path=matrix, original_agent_id="fixture-author")
        event = transition("pre-review-passed", matrix_path=matrix, pre_review_evidence_paths=[result["evidence_path"]])
        self.assertEqual(event["status"], "pre-review-passed")


if __name__ == "__main__":
    unittest.main()
