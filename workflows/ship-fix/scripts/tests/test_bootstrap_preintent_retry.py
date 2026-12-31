"""Detached bootstrap retries only confirmed pre-intent worker failures."""

from datetime import timedelta
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from autonomous_schedule_fixtures import AutonomousScheduleFixture, bootstrap, supervisor


class BootstrapPreintentRetryTests(AutonomousScheduleFixture, unittest.TestCase):
    def test_controller_observation_must_not_import_excluded_supervisor(self):
        contract = self.project / "plans/.fix-runs/adopted/contract.json"
        contract.parent.mkdir(parents=True)
        contract.write_text(json.dumps({"repo_paths": {"helpers": str(Path(bootstrap.__file__).parent)},
                                        "read_excludes": {"helpers": ["autonomous_supervisor.py"]}}))
        recorded = {"contract_path": str(contract)}
        with patch.object(bootstrap, "supervisor_module") as supervisor_loader:
            result = bootstrap.controller_result(self.project, "fix", recorded, ())
        self.assertEqual("uncertain", result["status"])
        supervisor_loader.assert_not_called()

    def test_controller_observation_must_not_import_inherited_excluded_supervisor(self):
        contract = self.project / "plans/.fix-runs/adopted/contract.json"
        contract.parent.mkdir(parents=True)
        contract.write_text("{}")
        policy = ((str(Path(bootstrap.__file__).parent), ("autonomous_supervisor.py",)),)
        with patch.object(bootstrap, "supervisor_module") as supervisor_loader:
            result = bootstrap.controller_result(self.project, "fix", {"contract_path": str(contract)}, policy)
        self.assertEqual("uncertain", result["status"])
        supervisor_loader.assert_not_called()

    def test_controller_completion_observation_retains_recorded_operation(self):
        contract = self.project / "plans/.fix-runs/adopted/contract.json"
        contract.parent.mkdir(parents=True)
        contract.write_text("{}")
        fake = SimpleNamespace(status=lambda _: {"status": "completed", "stage": "gates", "repo": "api",
                                                "phase_id": "gate-1"},
            workflow=SimpleNamespace(contract=lambda *args, **kwargs: {}),
            schedule=SimpleNamespace(completion_status=lambda *args, **kwargs:
                                     {"status": "completed", "certificate_path": "/run/cert"}),
            load=lambda _: SimpleNamespace(attach_budget=lambda current, *_: current), journal=bootstrap.journal,
            runtime=SimpleNamespace())
        with patch.object(bootstrap, "guard_helper_imports"), patch.object(bootstrap, "supervisor_module", return_value=fake):
            observed = bootstrap.controller_result(self.project, "fix", {"contract_path": str(contract)}, ())
        self.assertEqual(("completed", "gate-1", "/run/cert"),
                         (observed["status"], observed["phase_id"], observed["certificate_path"]))
        with patch.object(bootstrap, "guard_helper_imports"), patch.object(bootstrap, "supervisor_module", return_value=fake), \
             patch.object(fake.schedule, "completion_status", return_value={"status": "blocked", "stage": "archive"}):
            observed = bootstrap.controller_result(self.project, "fix", {"contract_path": str(contract)}, ())
        self.assertEqual(("blocked", "archive", "gate-1"),
                         (observed["status"], observed["stage"], observed["last_result"]["phase_id"]))

    def test_completed_bootstrap_controller_keeps_a_live_operation_uncertain(self):
        contract = self.project / "plans/.fix-runs/adopted/contract.json"
        contract.parent.mkdir(parents=True)
        contract.write_text("{}")
        diagnosis = supervisor.load("status_diagnosis")
        fake = Mock()
        fake.status.return_value = {"status": "completed", "stage": "gates", "repo": "api", "phase_id": "gate-1"}
        fake.workflow.contract.return_value = {"autonomy": {}}
        fake.workflow.review_budget_status.return_value = {"status": "valid", "used_passes": 0,
                                                          "limit": 2, "remaining_passes": 2}
        fake.schedule.completion_status.return_value = {"status": "completed", "certificate_path": "/run/cert"}
        fake.load.return_value = diagnosis
        fake.journal.inspect.return_value = {"status": "running"}
        fake.runtime.state = bootstrap.state
        with patch.object(bootstrap, "guard_helper_imports"), patch.object(bootstrap, "supervisor_module", return_value=fake):
            observed = bootstrap.controller_result(self.project, "fix", {"contract_path": str(contract)}, ())
        self.assertEqual(("uncertain", "completed", "observe"),
                         (observed["status"], observed["recorded_status"], observed["diagnosis"]["next_action"]))
        self.assertEqual("gate-1", observed["diagnosis"]["operation"])
        fake.status.return_value["observation"] = {"status": "running"}
        fake.schedule.completion_status.return_value = {"status": "blocked", "stage": "archive",
                                                        "reason": "Archive needs reconciliation"}
        for error in (ImportError("missing"), SyntaxError("invalid"), ValueError("bad evidence")):
            fake.load.side_effect = error
            with self.subTest(error=error), patch.object(bootstrap, "guard_helper_imports"), \
                 patch.object(bootstrap, "supervisor_module", return_value=fake):
                observed = bootstrap.controller_result(self.project, "fix", {"contract_path": str(contract)}, ())
            self.assertEqual(("uncertain", "archive", "Archive needs reconciliation"),
                             (observed["status"], observed["last_result"]["stage"], observed["last_result"]["reason"]))
            self.assertEqual(str(error), observed["controller_observation_error"])
            diagnostic = diagnosis.attach(observed)["diagnosis"]
            self.assertEqual(("archive", "observe"), (diagnostic["stage"], diagnostic["next_action"]))

    def test_helper_import_guard_rejects_symlink_to_excluded_target(self):
        installation = self.project / "fixture-install"
        library, scripts = installation / "lib", installation / "scripts"
        library.mkdir(parents=True)
        scripts.mkdir()
        secret = self.project / "excluded.py"
        secret.write_text("raise AssertionError('must not import')")
        (library / "helper.py").symlink_to(secret)
        policies = ((str(self.project), ("excluded.py",)),)
        with patch.object(bootstrap, "__file__", str(library / "autonomous_bootstrap.py")):
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                bootstrap.guard_helper_imports(policies)

    def test_helper_import_guard_rejects_permitted_symlink_and_scan_failure(self):
        installation = self.project / "fixture-install"
        library, scripts = installation / "lib", installation / "scripts"
        library.mkdir(parents=True)
        scripts.mkdir()
        external = self.project / "external"
        external.mkdir()
        (external / "module.py").write_text("pass")
        (library / "helper.py").symlink_to(external / "module.py")
        policies = ((str(external), ("excluded-dependency.py",)),)
        with patch.object(bootstrap, "__file__", str(library / "autonomous_bootstrap.py")):
            with self.assertRaisesRegex(ValueError, "Symlinked helper"):
                bootstrap.guard_helper_imports(policies)
            with patch.object(bootstrap.os, "scandir", side_effect=PermissionError("cannot enumerate")):
                with self.assertRaisesRegex(PermissionError, "cannot enumerate"):
                    bootstrap.guard_helper_imports(policies)

    def test_auto_status_must_guard_bootstrap_import_against_caller_exclusion(self):
        runner = bootstrap.load("runner", Path(bootstrap.__file__).parent.parent / "scripts/ship_run.py")
        repositories = [{"id": "helpers", "path": str(Path(bootstrap.__file__).parent)}]
        policy = {"read_excludes": {"helpers": ["autonomous_bootstrap.py"]}, "inherited_read_policy": None}
        args = ["auto-status", "--bootstrap-dir", str(self.project), "--repositories", json.dumps(repositories),
                "--read-policy", json.dumps(policy)]
        with patch.object(runner, "bootstrap_module", side_effect=AssertionError("bootstrap was imported")):
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                runner.main(args)
            data_alias = Path("/System/Volumes/Data") / Path(bootstrap.__file__).parent.relative_to("/")
            if data_alias.is_dir() and os.path.samefile(data_alias, Path(bootstrap.__file__).parent):
                repositories[0]["path"] = str(data_alias)
                args[args.index("--repositories") + 1] = json.dumps(repositories)
                with self.assertRaisesRegex(ValueError, "read_excludes"):
                    runner.main(args)

    def test_auto_status_checks_host_selected_target_before_contract_read(self):
        runner = bootstrap.load("runner", Path(bootstrap.__file__).parent.parent / "scripts/ship_run.py")
        selected = str(self.project / "selected/contract.json")
        other = str(self.project / "other/contract.json")
        selected_sha = "a" * 64
        repositories = [{"id": "api", "path": str(self.project)}]
        policy = {"read_excludes": {}, "inherited_read_policy": None}
        args = ["auto-status", "--bootstrap-dir", str(self.project), "--repositories", json.dumps(repositories),
                "--read-policy", json.dumps(policy), "--target-contract", selected, "--target-sha256", selected_sha]
        retargeted = {"status": "completed", "contract_path": other, "controller_contract_sha256": "b" * 64,
                      "bootstrap_target_receipt": {"event": "bootstrap-target", "contract_path": other,
                                                   "contract_sha256": "b" * 64}}
        with patch.object(runner, "bootstrap_module", return_value=bootstrap), \
             patch.object(bootstrap, "status", return_value=retargeted) as observe, \
             patch.object(bootstrap.state, "capture_open", side_effect=AssertionError("Retargeted contract opened")):
            result = runner.main(args)
        self.assertEqual("uncertain", result["status"])
        self.assertTrue(result["reconciliation_required"])
        self.assertIn("caller-selected contract", result["reason"])
        self.assertEqual((selected, selected_sha), observe.call_args.kwargs["expected_target"])

    def test_auto_status_requires_both_host_selected_target_fields(self):
        runner = bootstrap.load("runner", Path(bootstrap.__file__).parent.parent / "scripts/ship_run.py")
        args = ["auto-status", "--bootstrap-dir", str(self.project), "--repositories",
                json.dumps([{"id": "api", "path": str(self.project)}]), "--read-policy",
                json.dumps({"read_excludes": {}, "inherited_read_policy": None}),
                "--target-contract", str(self.project / "contract.json")]
        with patch.object(runner, "bootstrap_module") as loader:
            with self.assertRaisesRegex(ValueError, "supplied together"):
                runner.main(args)
            loader.assert_not_called()

    def test_auto_status_diagnoses_matching_host_selected_target(self):
        runner = bootstrap.load("runner", Path(bootstrap.__file__).parent.parent / "scripts/ship_run.py")
        contract = self.project / "selected/contract.json"
        contract.parent.mkdir()
        contract.write_text("{}")
        digest = hashlib.sha256(contract.read_bytes()).hexdigest()
        repositories = [{"id": "api", "path": str(self.project)}]
        policy = {"read_excludes": {}, "inherited_read_policy": None}
        args = ["auto-status", "--bootstrap-dir", str(self.project), "--repositories", json.dumps(repositories),
                "--read-policy", json.dumps(policy), "--target-contract", str(contract), "--target-sha256", digest,
                "--controller-config-sha256", "c" * 64]
        recorded = {"status": "blocked", "contract_path": str(contract), "controller_contract_sha256": digest,
                    "bootstrap_target_receipt": {"event": "bootstrap-target", "contract_path": str(contract),
                                                 "contract_sha256": digest}}
        diagnosis = supervisor.load("status_diagnosis")
        fake_supervisor = SimpleNamespace(load=lambda _: diagnosis, workflow=supervisor.workflow,
                                          journal=supervisor.journal, runtime=supervisor.runtime,
                                          stopped_attribution_observation=supervisor.stopped_attribution_observation,
                                          author_observation_request=supervisor.author_observation_request,
                                          reviewer_observation_request=supervisor.reviewer_observation_request,
                                          operation_observation_request=supervisor.operation_observation_request,
                                          author_handoff_request=supervisor.author_handoff_request,
                                          reviewer_handoff_request=supervisor.reviewer_handoff_request)
        with patch.object(runner, "bootstrap_module", return_value=bootstrap), \
             patch.object(bootstrap, "status", return_value=recorded) as observe, \
             patch.object(runner, "supervisor_module", return_value=fake_supervisor), \
             patch.object(diagnosis, "attach_budget", side_effect=lambda result, *_args: result) as attach:
            result = runner.main(args)
        self.assertEqual("blocked", result["status"])
        self.assertEqual(str(contract), result["contract_path"])
        self.assertEqual("c" * 64, observe.call_args.kwargs["expected_config_sha256"])
        attach.assert_called_once()

    def test_auto_status_config_hash_requires_host_selected_target(self):
        runner = bootstrap.load("runner", Path(bootstrap.__file__).parent.parent / "scripts/ship_run.py")
        args = ["auto-status", "--bootstrap-dir", str(self.project), "--repositories",
                json.dumps([{"id": "api", "path": str(self.project)}]), "--read-policy",
                json.dumps({"read_excludes": {}, "inherited_read_policy": None}),
                "--controller-config-sha256", "c" * 64]
        with patch.object(runner, "bootstrap_module") as loader:
            with self.assertRaisesRegex(ValueError, "requires the caller-selected contract"):
                runner.main(args)
            loader.assert_not_called()

    def test_controller_observation_forwards_independently_retained_config_hash(self):
        contract = self.project / "plans/.fix-runs/adopted/contract.json"
        contract.parent.mkdir(parents=True)
        contract.write_text("{}")
        digest = hashlib.sha256(contract.read_bytes()).hexdigest()
        recorded = {"contract_path": str(contract), "bootstrap_target_receipt": {"event": "bootstrap-target",
                    "contract_path": str(contract), "contract_sha256": digest}}
        fake = SimpleNamespace(status=Mock(return_value={"status": "blocked"}))
        with patch.object(bootstrap, "guard_helper_imports"), patch.object(bootstrap, "supervisor_module", return_value=fake):
            observed = bootstrap.controller_result(self.project, "fix", recorded, (),
                                                    expected_target=(str(contract), digest),
                                                    expected_config_sha256="d" * 64)
        self.assertEqual("blocked", observed["status"])
        self.assertEqual("d" * 64, fake.status.call_args.kwargs["expected_config_sha256"])

    def test_controller_observation_exposes_the_verified_start_config_hash(self):
        contract = self.project / "plans/.fix-runs/adopted/contract.json"
        contract.parent.mkdir(parents=True)
        contract.write_text("{}")
        digest = hashlib.sha256(contract.read_bytes()).hexdigest()
        operations = contract.parent / "operations"
        operations.mkdir()
        config = operations / "supervisor-config.json"
        config.write_text(json.dumps({"contract_path": str(contract), "contract_sha256": digest}))
        config_hash = hashlib.sha256(config.read_bytes()).hexdigest()
        receipt = {"event": "bootstrap-target", "contract_path": str(contract), "contract_sha256": digest}
        recorded = {"contract_path": str(contract), "bootstrap_target_receipt": receipt,
                    "bootstrap_response": {"status": "running", "contract_path": str(contract),
                                           "controller_config_sha256": config_hash}}
        fake = SimpleNamespace(status=Mock(return_value={"status": "running"}))
        with patch.object(bootstrap, "guard_helper_imports"), patch.object(bootstrap, "supervisor_module", return_value=fake):
            observed = bootstrap.controller_result(self.project, "fix", recorded, (), expected_target=(str(contract), digest))
            self.assertEqual(config_hash, observed["controller_config_sha256"])
            self.assertEqual("bootstrap-response", observed["controller_config_sha256_source"])
            config.write_text("{}")
            changed = bootstrap.controller_result(self.project, "fix", recorded, (), expected_target=(str(contract), digest))
        self.assertEqual("uncertain", changed["status"])
        self.assertNotIn("controller_config_sha256", changed)

    def test_auto_status_rejects_malformed_repository_mapping_before_import(self):
        runner = bootstrap.load("runner", Path(bootstrap.__file__).parent.parent / "scripts/ship_run.py")
        policy = {"read_excludes": {}, "inherited_read_policy": None}
        for repositories in ([], [{"id": "", "path": str(self.project)}],
                             [{"id": "api", "path": "relative"}]):
            args = ["auto-status", "--bootstrap-dir", str(self.project), "--repositories", json.dumps(repositories),
                    "--read-policy", json.dumps(policy)]
            with self.subTest(repositories=repositories), patch.object(runner, "bootstrap_module") as loader:
                with self.assertRaises(ValueError):
                    runner.main(args)
                loader.assert_not_called()

    def test_auto_status_rejects_exclusion_with_symlinked_parent_before_import(self):
        runner = bootstrap.load("runner", Path(bootstrap.__file__).parent.parent / "scripts/ship_run.py")
        alias = self.project / "helper-alias"
        alias.symlink_to(Path(bootstrap.__file__).parent, target_is_directory=True)
        repositories = [{"id": "api", "path": str(self.project)}]
        for origin in ("caller", "inherited"):
            declaration = {"repo_paths": {"api": str(self.project)},
                           "read_excludes": {"api": ["helper-alias/autonomous_bootstrap.py"]}}
            policy = {"read_excludes": declaration["read_excludes"] if origin == "caller" else {},
                      "inherited_read_policy": declaration if origin == "inherited" else None}
            args = ["auto-status", "--bootstrap-dir", str(self.project), "--repositories", json.dumps(repositories),
                    "--read-policy", json.dumps(policy)]
            with self.subTest(origin=origin), patch.object(runner, "bootstrap_module") as loader:
                with self.assertRaises((ValueError, OSError)):
                    runner.main(args)
                loader.assert_not_called()
        excluded = self.project / "private"
        excluded.mkdir()
        (excluded / "autonomous_bootstrap.py").symlink_to(Path(bootstrap.__file__))
        policy = {"read_excludes": {"api": ["private/autonomous_bootstrap.py"]}, "inherited_read_policy": None}
        args[-1] = json.dumps(policy)
        with patch.object(runner, "bootstrap_module") as loader:
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                runner.main(args)
            loader.assert_not_called()

    def test_auto_status_must_guard_bootstrap_import_against_inherited_exclusion(self):
        runner = bootstrap.load("runner", Path(bootstrap.__file__).parent.parent / "scripts/ship_run.py")
        inherited = {"repo_paths": {"helpers": str(Path(bootstrap.__file__).parent)},
                     "read_excludes": {"helpers": ["autonomous_bootstrap.py"]}}
        policy = {"read_excludes": {}, "inherited_read_policy": inherited}
        args = ["auto-status", "--bootstrap-dir", str(self.project), "--repositories", json.dumps([{"id": "api", "path": str(self.project)}]),
                "--read-policy", json.dumps(policy)]
        with patch.object(runner, "bootstrap_module", side_effect=AssertionError("bootstrap was imported")):
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                runner.main(args)
            inherited["repo_paths"]["helpers"] = "//" + str(Path(bootstrap.__file__).parent).lstrip("/")
            args[-1] = json.dumps(policy)
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                runner.main(args)
            data_alias = Path("/System/Volumes/Data") / Path(bootstrap.__file__).parent.relative_to("/")
            if data_alias.is_dir() and os.path.samefile(data_alias, Path(bootstrap.__file__).parent):
                inherited["repo_paths"]["helpers"] = str(data_alias)
                args[-1] = json.dumps(policy)
                with self.assertRaisesRegex(ValueError, "read_excludes"):
                    runner.main(args)

    def test_initial_import_guard_refuses_aliases_and_symlinked_helpers(self):
        runner = bootstrap.load("runner", Path(bootstrap.__file__).parent.parent / "scripts/ship_run.py")
        installation = self.project / "fixture-install"
        library, scripts = installation / "lib", installation / "scripts"
        library.mkdir(parents=True)
        scripts.mkdir()
        (scripts / "ship_run.py").write_text("pass")
        helper = library / "module.py"
        helper.write_text("pass")
        policy = {"read_excludes": {"helpers": ["MODULE.PY"]}, "inherited_read_policy": None}
        with patch.object(runner, "__file__", str(scripts / "ship_run.py")):
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                runner.guard_initial_imports([{"id": "helpers", "path": str(library)}], policy)
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                runner.guard_initial_imports([{"id": "helpers", "path": "//" + str(library).lstrip("/")}], policy)
            alias = self.project / "library-alias"
            alias.symlink_to(library, target_is_directory=True)
            with self.assertRaises(OSError):
                runner.guard_initial_imports([{"id": "helpers", "path": str(alias)}], policy)
            policy = {"read_excludes": {"helpers": ["unrelated"]}, "inherited_read_policy": None}
            external = self.project / "external"
            external.mkdir()
            helper.unlink()
            helper.symlink_to(self.project / "target.py")
            with self.assertRaisesRegex(ValueError, "Symlinked helper"):
                runner.guard_initial_imports([{"id": "helpers", "path": str(external)}], policy)
            helper.unlink()
            uppercase = library / "module.PY"
            uppercase.symlink_to(self.project / "target.py")
            with self.assertRaisesRegex(ValueError, "Symlinked helper"):
                runner.guard_initial_imports([{"id": "helpers", "path": str(external)}], policy)
            uppercase.unlink()
            cache = library / "__pycache__"
            cache.symlink_to(external, target_is_directory=True)
            with self.assertRaises(OSError):
                runner.guard_initial_imports([{"id": "helpers", "path": str(external)}], policy)
            cache.unlink()
            cache.mkdir()
            (cache / "module.cpython-314.pyc").symlink_to(self.project / "target.py")
            with self.assertRaisesRegex(ValueError, "Symlinked helper bytecode"):
                runner.guard_initial_imports([{"id": "helpers", "path": str(external)}], policy)
            (cache / "module.cpython-314.pyc").unlink()
            self.assertIsNone(runner.guard_initial_imports([{"id": "helpers", "path": str(external)}], policy))
            alias_entry = scripts / "runner"
            alias_entry.symlink_to(self.project / "target.py")
            with patch.object(runner, "__file__", str(alias_entry)):
                with self.assertRaisesRegex(ValueError, "Symlinked entry point"):
                    runner.guard_initial_imports([{"id": "helpers", "path": str(external)}], policy)

    def test_auto_status_never_rebinds_after_observation_or_diagnosis_failure(self):
        contract = self.project / "plans/.fix-runs/adopted/contract.json"
        contract.parent.mkdir(parents=True)
        contract.write_text("{}")
        expected = hashlib.sha256(contract.read_bytes()).hexdigest()
        runner = bootstrap.load("runner", Path(bootstrap.__file__).parent.parent / "scripts/ship_run.py")
        diagnosis = supervisor.load("status_diagnosis")
        args = ["auto-status", "--bootstrap-dir", str(contract.parent), "--repositories", json.dumps([{"id": "api", "path": str(self.project)}]),
                "--read-policy", json.dumps({"read_excludes": {}, "inherited_read_policy": None})]
        fake_supervisor = SimpleNamespace(load=lambda _: diagnosis, workflow=supervisor.workflow,
                                          journal=supervisor.journal, runtime=supervisor.runtime)
        def observe(result, attach):
            with patch.object(runner, "bootstrap_module", return_value=bootstrap), \
                 patch.object(bootstrap, "status", return_value=result), \
                 patch.object(runner, "supervisor_module", return_value=fake_supervisor), \
                 patch.object(diagnosis, "attach_budget", side_effect=attach) as budget:
                return runner.main(args), budget.call_count

        nested = {"status": "uncertain", "contract_path": str(contract), "controller_observation_error": "receipt mismatch",
                  "deadline_at": "2031-01-01T00:00:00+00:00", "bootstrap_deadline_at": "invalid",
                  "bootstrap_observation": {"bootstrap_target_receipt": {"contract_sha256": expected}},
                  "last_result": {"stage": "gates", "repo": "api", "phase_id": "gate-1",
                                  "diagnostic_path": "/observed/diagnostic", "technical_retries_used": 1,
                                  "technical_retries_limit": 2, "phase_status": "failed", "failure": "timeout",
                                  "deadline_at": "2030-01-01T00:00:00+00:00",
                                  "deadline_audit_error": "deadline unavailable",
                                  "precheck": {"used_passes": 1, "limit": 3, "remaining_passes": 1,
                                               "reserved_passes": 1, "historical_used_passes": 2,
                                               "cumulative_used_passes": 3,
                                               "gate_fix_budget": {"cumulative_used_attempts": 2, "limit": 3,
                                                                   "remaining_attempts": 1}}}}
        result, calls = observe(nested, AssertionError("must not inspect budget"))
        self.assertEqual(("uncertain", True, 0), (result["status"], result["reconciliation_required"], calls))
        self.assertEqual("inspect-evidence", result["diagnosis"]["next_action"])
        self.assertEqual(("gates", "api", "gate-1"), tuple(result["diagnosis"][key] for key in ("stage", "repo", "operation")))
        self.assertEqual({"used": 1, "limit": 2, "remaining": 1}, result["diagnosis"]["budgets"]["technical_retries"])
        self.assertEqual("/observed/diagnostic", result["diagnosis"]["evidence"]["diagnostic_path"])
        self.assertEqual("timeout", result["diagnosis"]["evidence"]["failure"])
        self.assertEqual("failed", result["diagnosis"]["operation_status"])
        self.assertEqual("2030-01-01T00:00:00+00:00", result["diagnosis"]["deadline_at"])
        self.assertEqual("Invalid recorded deadline", result["diagnosis"]["deadline_error"])
        self.assertEqual("deadline unavailable", result["diagnosis"]["deadline_audit_error"])
        self.assertEqual({"used": 1, "limit": 3, "remaining": 1, "reserved": 1,
                          "historical_used": 2, "cumulative_used": 3}, result["diagnosis"]["budgets"]["review_fix"])
        self.assertEqual({"used": 2, "limit": 3, "remaining": 1}, result["diagnosis"]["budgets"]["gate_fix"])
        previous = nested["last_result"]["precheck"]
        nested["last_result"]["precheck"] = {"status": "blocked", "budget": previous}
        result, calls = observe(nested, AssertionError("must not inspect budget"))
        self.assertEqual({"used": 1, "limit": 3, "remaining": 1, "reserved": 1,
                          "historical_used": 2, "cumulative_used": 3}, result["diagnosis"]["budgets"]["review_fix"])
        self.assertEqual({"used": 2, "limit": 3, "remaining": 1}, result["diagnosis"]["budgets"]["gate_fix"])
        nested["last_result"]["precheck"] = previous
        nested["unresolved_operations"] = [{"observation": {"status": "uncertain", "process": {"status": "running"}}}]
        result, calls = observe(nested, AssertionError("must not inspect budget"))
        self.assertEqual(("uncertain", "observe", 0), (result["status"], result["diagnosis"]["next_action"], calls))
        nested["unresolved_operations"] = [{"error": "Worker outcome is unconfirmed"}]
        result, calls = observe(nested, AssertionError("must not inspect budget"))
        self.assertEqual(("uncertain", "observe", 0), (result["status"], result["diagnosis"]["next_action"], calls))
        nested["unresolved_operations"] = [{"error": "Worker outcome is unconfirmed", "observation": {
            "status": "uncertain", "process": {"status": "exited"}}}]
        result, calls = observe(nested, AssertionError("must not inspect budget"))
        self.assertEqual(("uncertain", "inspect-evidence", 0),
                         (result["status"], result["diagnosis"]["next_action"], calls))
        self.assertIsNone(result["diagnosis"]["uncertain_operations"][0]["operation"])
        nested["unresolved_operations"][0]["observation"]["status"] = "running"
        result, calls = observe(nested, AssertionError("must not inspect budget"))
        self.assertEqual(("inspect-evidence", 0), (result["diagnosis"]["next_action"], calls))
        nested["unresolved_operations"][0]["observation"]["status"] = "absent"
        result, calls = observe(nested, AssertionError("must not inspect budget"))
        self.assertEqual(("inspect-evidence", 0), (result["diagnosis"]["next_action"], calls))
        nested["unresolved_operations"] = [{"error": "malformed evidence"}]
        result, calls = observe(nested, AssertionError("must not inspect budget"))
        self.assertEqual(("uncertain", "inspect-evidence", 0), (result["status"], result["diagnosis"]["next_action"], calls))
        nested.pop("last_result")
        nested["stage"] = "bootstrap"
        nested["reason"] = "Completed bootstrap response conflicts with controller observation"
        nested["bootstrap_response"] = {"status": "completed"}
        nested["controller_observation"] = {"status": "blocked", "stage": "gates", "repo": "api",
                                             "phase_id": "gate-1", "reason": "service unavailable",
                                             "diagnostic_path": "/observed/diagnostic"}
        result, calls = observe(nested, AssertionError("must not inspect budget"))
        self.assertEqual(("gates", "api", "gate-1"),
                         tuple(result["diagnosis"][key] for key in ("stage", "repo", "operation")))
        self.assertEqual("service unavailable", result["diagnosis"]["operation_reason"])
        self.assertEqual("/observed/diagnostic", result["diagnosis"]["evidence"]["diagnostic_path"])
        self.assertEqual(("inspect-evidence", 0), (result["diagnosis"]["next_action"], calls))
        nested["controller_observation"] = {"status": "blocked", "stage": "archive",
            "reason": "Archive needs reconciliation", "completion_revalidation": True,
            "last_result": {"status": "completed", "stage": "gates", "repo": "api", "phase_id": "gate-1",
                            "observation": {"status": "running"}}}
        result, calls = observe(nested, AssertionError("must not inspect budget"))
        self.assertEqual(("archive", "observe", 0),
                         (result["diagnosis"]["stage"], result["diagnosis"]["next_action"], calls))
        self.assertEqual("Archive needs reconciliation", result["diagnosis"]["operation_reason"])
        nested["controller_observation"]["last_result"].pop("observation")
        result, calls = observe(nested, AssertionError("must not inspect budget"))
        self.assertEqual(("archive", "inspect-evidence", 0),
                         (result["diagnosis"]["stage"], result["diagnosis"]["next_action"], calls))
        self.assertEqual("gate-1", result["diagnosis"]["uncertain_operations"][0]["operation"])
        nested_controller = {"status": "uncertain", "phase_id": "gate-1", "dependency_observation": {
            "status": "uncertain", "operation": "gate-1", "process": {"status": "exited"}}}
        separate = {"status": "uncertain", "controller_observation_error": "receipt mismatch",
                    "controller_observations": [{"operation": "bootstrap-1", "controller": nested_controller}]}
        result, calls = observe(separate, AssertionError("must not inspect budget"))
        self.assertEqual(("inspect-evidence", 0), (result["diagnosis"]["next_action"], calls))
        self.assertEqual("bootstrap-1", result["diagnosis"]["uncertain_operations"][0]["bootstrap_operation"])
        nested_controller["dependency_observation"]["operation"] = "other"
        result, calls = observe(separate, AssertionError("must not inspect budget"))
        self.assertEqual(("observe", 0), (result["diagnosis"]["next_action"], calls))
        self.assertEqual("other", result["diagnosis"]["uncertain_operations"][0]["operation"])
        nested_controller["dependency_observation"].pop("operation")
        result, calls = observe(separate, AssertionError("must not inspect budget"))
        self.assertEqual(("observe", 0), (result["diagnosis"]["next_action"], calls))
        self.assertIsNone(result["diagnosis"]["uncertain_operations"][0]["operation"])
        dependency = {"status": "uncertain", "operation": "gate-1", "process": {"status": "exited"}}
        ordinary = {"status": "uncertain", "controller_observation_error": "receipt mismatch", "last_result": {
            "status": "uncertain", "stage": "gates", "phase_id": "gate-1", "dependency_observation": dependency}}
        result, calls = observe(ordinary, AssertionError("must not inspect budget"))
        self.assertEqual(("inspect-evidence", 0), (result["diagnosis"]["next_action"], calls))
        dependency["operation"] = "other"
        result, calls = observe(ordinary, AssertionError("must not inspect budget"))
        self.assertEqual(("observe", 0), (result["diagnosis"]["next_action"], calls))
        dependency.pop("operation")
        result, calls = observe(ordinary, AssertionError("must not inspect budget"))
        self.assertEqual(("observe", 0), (result["diagnosis"]["next_action"], calls))
        root = {**ordinary["last_result"], "controller_observation_error": "receipt mismatch"}
        result, calls = observe(root, AssertionError("must not inspect budget"))
        self.assertEqual(("observe", 0), (result["diagnosis"]["next_action"], calls))
        dependency["operation"] = "other"
        result, calls = observe(root, AssertionError("must not inspect budget"))
        self.assertEqual(("observe", 0), (result["diagnosis"]["next_action"], calls))
        dependency["operation"] = "gate-1"
        result, calls = observe(root, AssertionError("must not inspect budget"))
        self.assertEqual(("inspect-evidence", 0), (result["diagnosis"]["next_action"], calls))
        nested["controller_observation"] = {"status": "blocked", "stage": "gates", "repo": "api",
                                             "phase_id": "gate-1", "reason": "service unavailable",
                                             "diagnostic_path": "/observed/diagnostic"}
        nested["controller_observation"]["unresolved_operations"] = [
            {"operation": "gate-1", "error": "Worker outcome is unconfirmed"}]
        result, calls = observe(nested, AssertionError("must not inspect budget"))
        self.assertEqual(("observe", 0), (result["diagnosis"]["next_action"], calls))
        for key in ("observation", "dependency_observation"):
            with self.subTest(key=key):
                nested.pop("unresolved_operations")
                nested["controller_observation"] = {"status": "uncertain", "last_result": {
                    "stage": "gates", key: {"status": "running"}}}
                result, calls = observe(nested, AssertionError("must not inspect budget"))
                self.assertEqual(("observe", 0), (result["diagnosis"]["next_action"], calls))
                nested["unresolved_operations"] = [{"operation": "bootstrap-1", "error": "outer evidence missing"}]
        nested["controller_observation"] = {"status": "uncertain", "unresolved_operations": [
            {"operation": "gate-1", "error": "Worker outcome is unconfirmed"}]}
        result, calls = observe(nested, AssertionError("must not inspect budget"))
        self.assertEqual(("observe", 0), (result["diagnosis"]["next_action"], calls))
        self.assertEqual(["bootstrap-1", "gate-1"],
                         [item["operation"] for item in result["diagnosis"]["evidence"]["unresolved_operations"]])
        nested.pop("unresolved_operations")
        nested["controller_observation"] = {"status": "blocked", "reason": "guard retry limit reached",
                                            "last_result": {"stage": "gates", "reason": "service unavailable"}}
        result, calls = observe(nested, AssertionError("must not inspect budget"))
        self.assertEqual(nested["reason"], result["diagnosis"]["bootstrap_reason"])
        self.assertEqual("guard retry limit reached", result["diagnosis"]["controller_reason"])
        self.assertEqual("service unavailable", result["diagnosis"]["operation_reason"])
        self.assertEqual(0, calls)
        nested["controller_observation"] = {"status": "blocked", "stage": "gates", "repo": "api", "phase_id": "gate-1",
                                            "technical_retries_used": 1, "technical_retries_limit": 2,
                                            "last_result": {"status": "blocked", "reason": "older result"}}
        result, calls = observe(nested, AssertionError("must not inspect budget"))
        self.assertEqual(("gates", "api", "gate-1"),
                         tuple(result["diagnosis"][key] for key in ("stage", "repo", "operation")))
        self.assertEqual({"used": 1, "limit": 2, "remaining": 1}, result["diagnosis"]["budgets"]["technical_retries"])
        self.assertIsNone(result["diagnosis"]["operation_reason"])
        self.assertEqual("older result", result["diagnosis"]["last_result_reason"])
        nested["controller_observation"]["last_result"]["phase_id"] = "prior-gate"
        nested["controller_observation"]["diagnostic_path"] = "/run/gate-1"
        nested["controller_observation"]["last_result"]["diagnostic_path"] = "/run/prior-gate"
        nested["controller_observation"]["last_result"]["dependency_observation"] = {
            "status": "running", "operation": "probe-after"}
        result, calls = observe(nested, AssertionError("must not inspect budget"))
        self.assertEqual(("observe", 0), (result["diagnosis"]["next_action"], calls))
        self.assertEqual("gate-1", result["diagnosis"]["operation"])
        self.assertEqual("probe-after", result["diagnosis"]["active_operations"][0]["operation"])
        self.assertEqual(2, result["diagnosis"]["active_operations"][0]["layer"])
        self.assertEqual("prior-gate", result["diagnosis"]["active_operations"][0]["scope"]["phase_id"])
        self.assertEqual("/run/gate-1", result["diagnosis"]["evidence"]["diagnostic_path"])
        self.assertEqual("/run/prior-gate", result["diagnosis"]["recorded_contexts"][-1]["evidence"]["diagnostic_path"])
        nested["controller_observation"]["last_result"].pop("dependency_observation")
        nested["controller_observation"]["last_result"]["status"] = "running"
        result, calls = observe(nested, AssertionError("must not inspect budget"))
        self.assertEqual(("observe", "prior-gate", 0), (result["diagnosis"]["next_action"],
                         result["diagnosis"]["active_operations"][0]["operation"], calls))
        for reason in ("Check worker lock is busy", "Slice check worker lock is busy"):
            nested["controller_observation"]["last_result"] = {"status": "running", "reason": reason}
            result, calls = observe(nested, AssertionError("must not inspect budget"))
            self.assertEqual(("observe", reason, 0), (result["diagnosis"]["next_action"],
                             result["diagnosis"]["active_operations"][0]["reason"], calls))
        nested["controller_observation"]["last_result"] = {"status": "blocked", "reason": "older result"}
        nested["controller_observation"]["last_result"]["phase_id"] = "prior-gate"
        result, calls = observe(nested, AssertionError("must not inspect budget"))
        self.assertEqual(("gates", "api", "gate-1"),
                         tuple(result["diagnosis"][key] for key in ("stage", "repo", "operation")))
        self.assertEqual("prior-gate", result["diagnosis"]["recorded_contexts"][-1]["phase_id"])
        self.assertIsNone(result["diagnosis"]["operation_reason"])
        self.assertEqual("older result", result["diagnosis"]["last_result_reason"])
        nested["controller_observation"] = {"status": "blocked", "phase_id": "gate-1", "reason": "guard failed",
                                            "last_result": {"reason": "older result"}}
        result, calls = observe(nested, AssertionError("must not inspect budget"))
        self.assertIsNone(result["diagnosis"]["stage"])
        self.assertEqual("gate-1", result["diagnosis"]["operation"])
        self.assertEqual("guard failed", result["diagnosis"]["operation_reason"])
        self.assertEqual("older result", result["diagnosis"]["recorded_contexts"][-1]["reason"])
        nested["controller_observation"] = {"status": "uncertain", "reason": "Supervisor control operation is in progress"}
        result, calls = observe(nested, AssertionError("must not inspect budget"))
        self.assertEqual(("observe", 0), (result["diagnosis"]["next_action"], calls))

        completed = {"status": "completed", "contract_path": str(contract), "controller_contract_sha256": expected}
        contract.write_text('{"replacement":true}')
        result, calls = observe(completed, AssertionError("must not inspect replacement"))
        self.assertEqual(("uncertain", True, 0), (result["status"], result["reconciliation_required"], calls))

        contract.write_text("{}")
        def replace_during_diagnosis(result, *_):
            contract.write_text('{"replacement":true}')
            return {**result, "diagnosis": {}}
        result, calls = observe(completed, replace_during_diagnosis)
        self.assertEqual(("uncertain", True, 1), (result["status"], result["reconciliation_required"], calls))

        contract.write_text("{}")
        result, _ = observe(completed, lambda result, *_: {**result, "diagnosis": {"budget_error": "unreadable"}})
        self.assertEqual(("uncertain", True), (result["status"], result["reconciliation_required"]))
        completed["unresolved_operations"] = [{"error": "Worker outcome is unconfirmed"}]
        result, calls = observe(completed, ValueError("contract changed during diagnosis"))
        self.assertEqual(("uncertain", "observe", 1), (result["status"], result["diagnosis"]["next_action"], calls))
        nested["controller_observation"] = {"status": "blocked", "reason": "guard retry limit reached",
                                            "last_result": {"stage": "gates", "reason": "service unavailable"}}
        conflict = {**completed, "status": "uncertain", "stage": "bootstrap", "reason": nested["reason"],
                    "bootstrap_response": {"status": "completed"},
                    "controller_observation": nested["controller_observation"]}
        result, calls = observe(conflict, ValueError("contract changed during diagnosis"))
        self.assertEqual(nested["reason"], result["diagnosis"]["bootstrap_reason"])
        self.assertEqual("guard retry limit reached", result["diagnosis"]["controller_reason"])
        self.assertIn("contract changed", result["diagnosis"]["reason"])
        self.assertEqual(1, calls)

    def test_auto_status_guards_diagnosis_import_before_loading_it(self):
        contract = self.project / "plans/.fix-runs/adopted/contract.json"
        contract.parent.mkdir(parents=True)
        runner = bootstrap.load("runner", Path(bootstrap.__file__).parent.parent / "scripts/ship_run.py")
        restriction = {"repo_paths": {"helpers": str(Path(bootstrap.__file__).parent)},
                       "read_excludes": {"helpers": ["status_diagnosis.py"]}}
        for origin in ("declared", "inherited", "observation-error"):
            with self.subTest(origin=origin):
                contract.write_text(json.dumps(restriction if origin == "declared" else {}))
                result = {"status": "completed", "contract_path": str(contract),
                          "controller_contract_sha256": hashlib.sha256(contract.read_bytes()).hexdigest()}
                if origin == "observation-error":
                    result["controller_observation_error"] = "unverified contract"
                policy = {"read_excludes": {}, "inherited_read_policy": restriction if origin == "inherited" else None}
                args = ["auto-status", "--bootstrap-dir", str(contract.parent), "--repositories", json.dumps([{"id": "api", "path": str(self.project)}]),
                        "--read-policy", json.dumps(policy)]
                with patch.object(runner, "bootstrap_module", return_value=bootstrap), \
                     patch.object(bootstrap, "status", return_value=result), \
                     patch.object(runner, "supervisor_module") as supervisor_loader:
                    if origin == "inherited":
                        with self.assertRaisesRegex(ValueError, "read_excludes"):
                            runner.main(args)
                        supervisor_loader.assert_not_called()
                        continue
                    observed = runner.main(args)
                self.assertEqual("uncertain", observed["status"])
                self.assertEqual("inspect-evidence", observed["diagnosis"]["next_action"])
                supervisor_loader.assert_not_called()

        contract.write_text("{}")
        result = {"status": "completed", "contract_path": str(contract),
                  "controller_contract_sha256": hashlib.sha256(contract.read_bytes()).hexdigest()}
        policy = {"read_excludes": {}, "inherited_read_policy": None}
        args = ["auto-status", "--bootstrap-dir", str(contract.parent), "--repositories", json.dumps([{"id": "api", "path": str(self.project)}]),
                "--read-policy", json.dumps(policy)]
        with patch.object(runner, "bootstrap_module", return_value=bootstrap), \
             patch.object(bootstrap, "status", return_value=result), \
             patch.object(bootstrap, "guard_helper_imports", side_effect=PermissionError("cannot enumerate")), \
             patch.object(runner, "supervisor_module") as supervisor_loader:
            observed = runner.main(args)
        self.assertEqual("uncertain", observed["status"])
        self.assertIn("cannot enumerate", observed["reason"])
        supervisor_loader.assert_not_called()
        result = {"status": "running", "bootstrap_dir": str(contract.parent)}
        with patch.object(runner, "bootstrap_module", return_value=bootstrap), \
             patch.object(bootstrap, "status", return_value=result), \
             patch.object(bootstrap, "guard_helper_imports", side_effect=PermissionError("cannot enumerate")), \
             patch.object(runner, "supervisor_module") as supervisor_loader:
            observed = runner.main(args)
        self.assertEqual(("running", "bootstrap", "observe"),
                         (observed["status"], observed["diagnosis"]["stage"], observed["diagnosis"]["next_action"]))
        supervisor_loader.assert_not_called()

    def test_auto_status_fallback_retains_multiple_active_attempts(self):
        runner = bootstrap.load("runner", Path(bootstrap.__file__).parent.parent / "scripts/ship_run.py")
        result = {"status": "uncertain", "stage": "bootstrap", "controller_observation_error": "binding changed",
                  "contract_path": str(self.project / "plans/.fix-runs/adopted/contract.json"),
                  "unresolved_operations": [{"operation": "bootstrap-1", "observation": {"status": "running"}},
                                            {"operation": "bootstrap-2", "error": "Worker outcome is unconfirmed"}],
                  "controller_observations": [{"operation": "bootstrap-3", "controller": {
                      "status": "uncertain", "last_result": {"status": "running", "stage": "gates",
                                                                    "repo": "api", "phase_id": "gate-1"}}}]}
        policy = {"read_excludes": {}, "inherited_read_policy": None}
        args = ["auto-status", "--bootstrap-dir", str(self.project), "--repositories", json.dumps([{"id": "api", "path": str(self.project)}]),
                "--read-policy", json.dumps(policy)]
        with patch.object(runner, "bootstrap_module", return_value=bootstrap), \
             patch.object(bootstrap, "status", return_value=result), \
             patch.object(runner, "supervisor_module") as supervisor_loader:
            observed = runner.main(args)
        diagnostic = observed["diagnosis"]
        self.assertEqual("observe", diagnostic["next_action"])
        active = diagnostic["active_operations"]
        self.assertEqual({"bootstrap-1", "bootstrap-2"},
                         {item["operation"] for item in active if item["kind"] == "unresolved"})
        controller = next(item for item in active if item.get("bootstrap_operation") == "bootstrap-3")
        self.assertEqual("gate-1", controller["operation"])
        self.assertEqual({"stage": "gates", "repo": "api", "phase_id": "gate-1"}, controller["scope"])
        supervisor_loader.assert_not_called()
        result["unresolved_operations"] = []
        result["controller_observations"][0]["controller"] = {"status": "uncertain", "phase_id": "gate-1",
            "observation": {"status": "uncertain", "process": {"status": "exited"}}}
        with patch.object(runner, "bootstrap_module", return_value=bootstrap), \
             patch.object(bootstrap, "status", return_value=result), \
             patch.object(runner, "supervisor_module") as supervisor_loader:
            diagnostic = runner.main(args)["diagnosis"]
        self.assertEqual("inspect-evidence", diagnostic["next_action"])
        self.assertNotIn("active_operations", diagnostic)
        supervisor_loader.assert_not_called()

    def test_import_failures_require_reconciliation(self):
        contract = self.project / "plans/.fix-runs/adopted/contract.json"
        contract.parent.mkdir(parents=True)
        contract.write_text("{}")
        runner = bootstrap.load("runner", Path(bootstrap.__file__).parent.parent / "scripts/ship_run.py")
        recorded = {"contract_path": str(contract)}
        result = {"status": "completed", "contract_path": str(contract),
                  "controller_contract_sha256": hashlib.sha256(contract.read_bytes()).hexdigest()}
        policy = {"read_excludes": {}, "inherited_read_policy": None}
        args = ["auto-status", "--bootstrap-dir", str(contract.parent), "--repositories", json.dumps([{"id": "api", "path": str(self.project)}]),
                "--read-policy", json.dumps(policy)]
        for error in (ImportError("missing"), SyntaxError("invalid")):
            with self.subTest(error=type(error).__name__, phase="observation"), \
                 patch.object(bootstrap, "supervisor_module", side_effect=error):
                observed = bootstrap.controller_result(self.project, "fix", recorded, ())
                self.assertEqual("uncertain", observed["status"])
                self.assertTrue(observed["reconciliation_required"])
            with self.subTest(error=type(error).__name__, phase="diagnosis"), \
                 patch.object(runner, "bootstrap_module", return_value=bootstrap), \
                 patch.object(bootstrap, "status", return_value=result), \
                 patch.object(runner, "supervisor_module", return_value=SimpleNamespace(load=lambda _: (_ for _ in ()).throw(error))):
                observed = runner.main(args)
                self.assertEqual("uncertain", observed["status"])
                self.assertTrue(observed["reconciliation_required"])

    def test_legacy_contract_change_during_observation_requires_reconciliation(self):
        contract = self.project / "plans/.fix-runs/adopted/contract.json"
        contract.parent.mkdir(parents=True)
        contract.write_text("{}")
        def changed(_):
            contract.write_text('{"changed":true}')
            return {"status": "running"}
        with patch.object(bootstrap, "supervisor_module", return_value=SimpleNamespace(status=changed)):
            result = bootstrap.controller_result(self.project, "fix", {"contract_path": str(contract)}, ())
        self.assertEqual("uncertain", result["status"])
        self.assertTrue(result["reconciliation_required"])
        self.assertNotIn("controller_contract_sha256", result)

    def test_receipt_honors_adopted_contract_policy_before_observing_controller(self):
        contract = self.project / "plans/.fix-runs/adopted/contract.json"
        contract.parent.mkdir(parents=True)
        contract.write_text(json.dumps({"repo_paths": {"project": str(self.project)},
                                        "read_excludes": {"project": ["plans/.fix-runs/adopted/operations"]}}))
        recorded = {"contract_path": str(contract), "bootstrap_target_receipt":
                    {"contract_sha256": hashlib.sha256(contract.read_bytes()).hexdigest()}}
        with patch.object(bootstrap, "supervisor_module") as supervisor_loader:
            result = bootstrap.controller_result(self.project, "fix", recorded, ())
            self.assertEqual("uncertain", result["status"])
            self.assertTrue(result["reconciliation_required"])
            supervisor_loader.assert_not_called()
        with self.assertRaises(ValueError):
            supervisor.status(contract)
        inherited = bootstrap.state.read_policy_input(json.loads(contract.read_text()))
        contract.write_text("{}")
        with self.assertRaises(ValueError):
            supervisor.status(contract, inherited_policy=inherited)

    def test_blocked_response_after_receipt_does_not_recommend_start(self):
        contract = self.project / "plans/.fix-runs/adopted/contract.json"
        contract.parent.mkdir(parents=True)
        contract.write_text("{}")
        recorded = {"contract_path": str(contract), "bootstrap_target_receipt":
                    {"contract_sha256": hashlib.sha256(contract.read_bytes()).hexdigest()},
                    "bootstrap_response": {"status": "blocked", "stage": "bootstrap", "phase_id": "bootstrap-1",
                                           "reason": "startup failed", "diagnostic_path": "/run/stderr",
                                           "technical_retries_used": 1, "technical_retries_limit": 2}}
        fake = SimpleNamespace(status=lambda _: {"status": "not-started"})
        with patch.object(bootstrap, "supervisor_module", return_value=fake):
            result = bootstrap.controller_result(self.project, "fix", recorded, ())
        self.assertEqual("blocked", result["status"])
        self.assertEqual("startup failed", result["reason"])
        diagnostic = supervisor.load("status_diagnosis").attach(result)["diagnosis"]
        self.assertEqual("inspect-evidence", diagnostic["next_action"])
        self.assertEqual("bootstrap-1", diagnostic["operation"])
        self.assertEqual("/run/stderr", diagnostic["evidence"]["diagnostic_path"])
        self.assertEqual({"used": 1, "limit": 2, "remaining": 1}, diagnostic["budgets"]["technical_retries"])

    def test_receipt_response_with_contract_preserves_startup_failure(self):
        contract = self.project / "plans/.fix-runs/adopted/contract.json"
        contract.parent.mkdir(parents=True)
        contract.write_text("{}")
        config = {"project": str(self.project), "workflow": "fix", "target_receipt_protocol": 1}
        receipt = bootstrap.load("bootstrap_receipt")
        frame = {"schema_version": 1, "event": "bootstrap-target", "config_sha256": receipt.config_digest(config),
                 "contract_path": str(contract), "contract_sha256": hashlib.sha256(contract.read_bytes()).hexdigest(),
                 "preparation_status": "existing-run"}
        response = {"status": "blocked", "reason": "startup failed", "contract_path": str(contract)}
        raw = (json.dumps(frame) + "\n" + json.dumps(response) + "\n").encode()
        recorded = bootstrap.decode_result(raw, config, ())
        with patch.object(bootstrap, "supervisor_module", return_value=SimpleNamespace(status=lambda _: {"status": "not-started"})):
            result = bootstrap.controller_result(self.project, "fix", recorded, ())
        self.assertEqual("blocked", result["status"])
        self.assertEqual(response, result["bootstrap_response"])

    def test_selected_target_requires_receipt_before_opening_contract(self):
        contract = self.project / "plans/.fix-runs/adopted/contract.json"
        contract.parent.mkdir(parents=True)
        contract.write_text("{}")
        digest = hashlib.sha256(contract.read_bytes()).hexdigest()
        target = (str(contract), digest)
        legacy = {"project": str(self.project), "workflow": "fix"}
        raw_legacy = json.dumps({"status": "running", "contract_path": str(contract)}).encode()
        config = {**legacy, "target_receipt_protocol": 1}
        receipt = bootstrap.load("bootstrap_receipt")
        frame = {"schema_version": 1, "event": "bootstrap-target", "config_sha256": receipt.config_digest(config),
                 "contract_path": str(contract), "contract_sha256": digest, "preparation_status": "existing-run"}
        raw = (json.dumps(frame) + "\n").encode()
        with patch.object(bootstrap.journal, "file_sha256", side_effect=AssertionError("contract opened")):
            with self.assertRaisesRegex(ValueError, "caller selection"):
                bootstrap.decode_result(raw_legacy, legacy, (), expected_target=target)
            with self.assertRaisesRegex(ValueError, "caller selection"):
                bootstrap.decode_result(raw, config, (), expected_target=(str(contract), "0" * 64))
            with self.assertRaisesRegex(ValueError, "caller selection"):
                bootstrap.decode_result(raw, config, (), expected_target=(str(contract.parent / "other.json"), digest))
        selected = bootstrap.decode_result(raw, config, (), expected_target=target)
        self.assertEqual(frame, selected["bootstrap_target_receipt"])
        with patch.object(bootstrap.journal, "open_regular", side_effect=AssertionError("contract opened")):
            for recorded in ({"contract_path": str(contract)},
                             {"contract_path": str(contract), "bootstrap_target_receipt": {**frame, "contract_sha256": "0" * 64}},
                             {"contract_path": str(contract.parent / "other.json"), "bootstrap_target_receipt": frame}):
                result = bootstrap.controller_result(self.project, "fix", recorded, (), expected_target=target)
                self.assertEqual("uncertain", result["status"])
                self.assertTrue(result["reconciliation_required"])

    def test_bootstrap_status_checks_caller_target_before_controller_observation(self):
        args = self.args()
        with patch.object(bootstrap.journal, "start_worker", return_value=None):
            first = bootstrap.advance(*args)
        directory = Path(first["bootstrap_dir"])
        config = json.loads((directory / "bootstrap-config.json").read_text())
        contract = self.project / "plans/.fix-runs/adopted/contract.json"
        contract.parent.mkdir(parents=True)
        contract.write_text("{}")
        digest = hashlib.sha256(contract.read_bytes()).hexdigest()
        receipt = bootstrap.load("bootstrap_receipt")
        frame = {"schema_version": 1, "event": "bootstrap-target", "config_sha256": receipt.config_digest(config),
                 "contract_path": str(contract), "contract_sha256": digest, "preparation_status": "existing-run"}
        payload = json.dumps(config, sort_keys=True, ensure_ascii=True)
        argv = [sys.executable, "-I", "-B", str(Path(bootstrap.__file__).resolve()), "--worker"]
        intent = {"argv": argv, "cwd": str(self.project), "stdin_sha256": hashlib.sha256(payload.encode()).hexdigest(),
                  "locks": bootstrap.journal.repository_locks.paths([str(self.project)], write=False),
                  "policy_contract": None, "deadline": config["bootstrap_deadline_at"]}
        raw = (json.dumps(frame) + "\n" + json.dumps({"status": "blocked", "contract_path": str(contract)}) + "\n").encode()
        (directory / "bootstrap-1-stdout").write_bytes(raw)
        observed = {"status": "finished", "intent": intent,
                    "result": {"exit_code": 0, "stdout_sha256": hashlib.sha256(raw).hexdigest()}}
        inspect = lambda _, identifier: observed if identifier == "bootstrap-1" else {"status": "absent"}
        original_open = bootstrap.journal.open_regular
        def guarded_open(path, *args, **kwargs):
            if Path(path) == contract:
                self.fail("Bootstrap opened the unselected contract")
            return original_open(path, *args, **kwargs)
        with patch.object(bootstrap.journal, "inspect", side_effect=inspect), \
             patch.object(bootstrap.journal, "open_regular", side_effect=guarded_open), \
             patch.object(bootstrap.journal, "file_sha256", side_effect=AssertionError("contract opened")):
            result = bootstrap.status(self.project, directory, args[6], args[7], expected_target=(str(contract), "0" * 64))
        self.assertEqual("uncertain", result["status"])
        self.assertTrue(result["reconciliation_required"])
        with patch.object(bootstrap.journal, "inspect", side_effect=inspect), \
             patch.object(bootstrap, "supervisor_module", return_value=SimpleNamespace(status=lambda _: {"status": "blocked"})):
            result = bootstrap.status(self.project, directory, args[6], args[7], expected_target=(str(contract), digest))
        self.assertEqual(str(contract), result["contract_path"])
        self.assertEqual(digest, result["controller_contract_sha256"])
        (directory / "bootstrap-1-stderr").write_bytes(b"")
        observed.update(status="uncertain", process={"status": "exited", "stdout_sha256": hashlib.sha256(raw).hexdigest(),
                                                      "stderr_sha256": hashlib.sha256(b"").hexdigest()})
        original_sha = bootstrap.journal.file_sha256
        def guarded_sha(path):
            if Path(path) == contract:
                self.fail("Recovered bootstrap opened the unselected contract")
            return original_sha(path)
        with patch.object(bootstrap.journal, "inspect", side_effect=inspect), \
             patch.object(bootstrap.journal, "open_regular", side_effect=guarded_open), \
             patch.object(bootstrap.journal, "file_sha256", side_effect=guarded_sha):
            result = bootstrap.status(self.project, directory, args[6], args[7], expected_target=(str(contract), "0" * 64))
        self.assertEqual("uncertain", result["status"])
        self.assertTrue(result["reconciliation_required"])
        self.assertIn("caller selection", result["reason"])
        observed["status"] = "finished"
        config_path = directory / "bootstrap-config.json"
        config_path.write_text(json.dumps({**config, "bootstrap_deadline_at": "invalid"}))
        with patch.object(bootstrap.journal, "inspect", side_effect=inspect), \
             patch.object(bootstrap.journal, "open_regular", side_effect=guarded_open), \
             patch.object(bootstrap.journal, "file_sha256", side_effect=guarded_sha):
            result = bootstrap.status(self.project, directory, args[6], args[7], expected_target=(str(contract), "0" * 64))
        self.assertEqual("uncertain", result["status"])
        self.assertTrue(result["reconciliation_required"])
        self.assertIn("caller selection", result["unresolved_operations"][0]["error"])
        observed["status"] = "uncertain"
        def mixed_inspect(_, identifier):
            if identifier == "bootstrap-1":
                return observed
            return {"status": "running"} if identifier == "bootstrap-2" else {"status": "absent"}
        with patch.object(bootstrap.journal, "inspect", side_effect=mixed_inspect), \
             patch.object(bootstrap.journal, "open_regular", side_effect=guarded_open), \
             patch.object(bootstrap.journal, "file_sha256", side_effect=guarded_sha):
            result = bootstrap.status(self.project, directory, args[6], args[7], expected_target=(str(contract), "0" * 64))
        self.assertEqual("running", result["status"])
        self.assertTrue(any("caller selection" in item.get("error", "") for item in result["unresolved_operations"]))
        self.assertTrue(any(item.get("operation") == "bootstrap-2" for item in result["unresolved_operations"]))

    def test_receipt_alone_does_not_authorize_an_unobserved_start(self):
        contract = self.project / "plans/.fix-runs/adopted/contract.json"
        contract.parent.mkdir(parents=True)
        contract.write_text("{}")
        recorded = {"contract_path": str(contract), "bootstrap_target_receipt":
                    {"contract_sha256": hashlib.sha256(contract.read_bytes()).hexdigest()}}
        with patch.object(bootstrap, "supervisor_module", return_value=SimpleNamespace(status=lambda _: {"status": "not-started"})):
            result = bootstrap.controller_result(self.project, "fix", recorded, ())
        self.assertEqual("uncertain", result["status"])
        self.assertEqual("inspect-evidence", supervisor.load("status_diagnosis").attach(result)["diagnosis"]["next_action"])
        for status in ("running", "completed"):
            recorded["bootstrap_response"] = {"status": status, "contract_path": str(contract)}
            with self.subTest(status=status), patch.object(bootstrap, "supervisor_module", return_value=SimpleNamespace(status=lambda _: {"status": "not-started"})):
                result = bootstrap.controller_result(self.project, "fix", recorded, ())
                self.assertEqual("uncertain", result["status"])
                self.assertTrue(result["reconciliation_required"])
        recorded["bootstrap_response"] = {"status": "completed", "contract_path": str(contract)}
        for observed in ("blocked", "interrupted", "running"):
            with self.subTest(observed=observed), patch.object(bootstrap, "supervisor_module", return_value=SimpleNamespace(status=lambda _: {"status": observed})):
                result = bootstrap.controller_result(self.project, "fix", recorded, ())
                self.assertEqual("running" if observed == "running" else "uncertain", result["status"])
                self.assertTrue(result["reconciliation_required"])

    def test_receipt_contract_change_during_status_requires_reconciliation(self):
        contract = self.project / "plans/.fix-runs/adopted/contract.json"
        contract.parent.mkdir(parents=True)
        contract.write_text("{}")
        recorded = {"contract_path": str(contract), "bootstrap_target_receipt":
                    {"contract_sha256": hashlib.sha256(contract.read_bytes()).hexdigest()}}
        def changed(_):
            contract.write_text('{"changed":true}')
            return {"status": "running"}
        with patch.object(bootstrap, "supervisor_module", return_value=SimpleNamespace(status=changed)):
            result = bootstrap.controller_result(self.project, "fix", recorded, ())
        self.assertEqual("uncertain", result["status"])
        self.assertTrue(result["reconciliation_required"])
        self.assertEqual(recorded, result["bootstrap_observation"])

    def test_conflicting_completed_response_exposes_observed_controller_stage(self):
        contract = self.project / "plans/.fix-runs/adopted/contract.json"
        contract.parent.mkdir(parents=True)
        contract.write_text("{}")
        recorded = {"contract_path": str(contract), "bootstrap_response": {"status": "completed"}}
        current = {"status": "blocked", "stage": "gates", "repo": "api", "phase_id": "gate-1",
                   "reason": "service unavailable", "diagnostic_path": "/run/stderr"}
        with patch.object(bootstrap, "supervisor_module", return_value=SimpleNamespace(status=lambda _: current)):
            result = bootstrap.controller_result(self.project, "fix", recorded, ())
        diagnostic = supervisor.load("status_diagnosis").attach(result)["diagnosis"]
        self.assertEqual("uncertain", result["status"])
        self.assertEqual(("gates", "api", "gate-1"),
                         tuple(diagnostic[key] for key in ("stage", "repo", "operation")))
        self.assertEqual("service unavailable", diagnostic["operation_reason"])
        self.assertEqual("/run/stderr", diagnostic["evidence"]["diagnostic_path"])
        self.assertEqual("inspect-evidence", diagnostic["next_action"])

    def test_conflicting_completed_response_observes_busy_control_lock(self):
        contract = self.project / "plans/.fix-runs/adopted/contract.json"
        operations = contract.parent / "operations"
        operations.mkdir(parents=True, exist_ok=True)
        value = json.loads(Path(self.contract).read_text())
        value["run_id"] = contract.parent.name
        contract.write_text(json.dumps(value))
        recorded = {"contract_path": str(contract), "bootstrap_response": {"status": "completed"}}
        with bootstrap.state.open_directory(operations) as parent:
            descriptor = supervisor.lock_file(parent, "supervisor-control.lock")
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with patch.object(bootstrap, "supervisor_module", return_value=supervisor):
                    result = bootstrap.controller_result(self.project, "fix", recorded, ())
            finally:
                os.close(descriptor)
        self.assertEqual("uncertain", result["status"], result)
        self.assertIn("controller_observation", result, result)
        self.assertEqual("Supervisor control operation is in progress", result["controller_observation"]["reason"])
        diagnostic = supervisor.load("status_diagnosis").attach(result)["diagnosis"]
        self.assertEqual("observe", diagnostic["next_action"])

    def test_receipt_contract_change_during_running_controller_observation_is_rejected(self):
        contract = self.project / "plans/.fix-runs/adopted/contract.json"
        contract.parent.mkdir(parents=True)
        contract.write_text("{}")
        expected = hashlib.sha256(contract.read_bytes()).hexdigest()
        def changed(_):
            contract.write_text('{"changed":true}')
            return {"status": "running"}
        fake = SimpleNamespace(status=changed, journal=bootstrap.journal)
        runner = bootstrap.load("runner", Path(bootstrap.__file__).parent.parent / "scripts/ship_run.py")
        with self.assertRaisesRegex(ValueError, "changed during controller observation"):
            runner.controller_status_or_uncertain(fake, contract, expected_contract_sha256=expected)

    def test_controller_observation_error_is_not_hidden_by_later_completed_observation(self):
        args = self.args()
        with patch.object(bootstrap.journal, "start_worker", return_value=None):
            first = bootstrap.advance(*args)
        directory = Path(first["bootstrap_dir"])
        config_path = directory / "bootstrap-config.json"
        config = json.loads(config_path.read_text())
        config_path.write_text(json.dumps({**config, "bootstrap_deadline_at": "invalid"}))
        observed = {"status": "finished", "result": {"exit_code": 0}}
        def inspect(_, identifier):
            return observed if identifier in {"bootstrap-1", "bootstrap-2"} else {"status": "absent"}
        target = str(args[2] / "contract.json")
        def controller(_, __, ___, identifier, *rest):
            if identifier == "bootstrap-1":
                return {"status": "uncertain", "contract_path": target, "reconciliation_required": True,
                        "reason": "Controller observation failed"}
            return {"status": "completed", "contract_path": target}
        with patch.object(bootstrap.journal, "inspect", side_effect=inspect), \
             patch.object(bootstrap, "controller_from_invalid_binding", side_effect=controller):
            result = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("uncertain", result["status"])
        self.assertEqual("bootstrap-1", result["unresolved_operations"][0]["operation"])
        observations = [{"status": "blocked", "contract_path": target, "reason": "startup failed"},
                        {"status": "not-started", "contract_path": target}]
        with patch.object(bootstrap.journal, "inspect", side_effect=inspect), \
             patch.object(bootstrap, "controller_from_invalid_binding", side_effect=observations):
            result = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("uncertain", result["status"])
        self.assertTrue(result["reconciliation_required"])
        self.assertIn("Conflicting", result["reason"])

    def test_missing_output_after_inspection_requires_reconciliation(self):
        args = self.args()
        with patch.object(bootstrap.journal, "start_worker", return_value=None):
            first = bootstrap.advance(*args)
        directory = Path(first["bootstrap_dir"])
        config = json.loads((directory / "bootstrap-config.json").read_text())
        payload = json.dumps(config, sort_keys=True, ensure_ascii=True)
        intent = {"argv": [sys.executable, "-I", "-B", str(Path(bootstrap.__file__).resolve()), "--worker"],
                  "cwd": str(self.project), "stdin_sha256": hashlib.sha256(payload.encode()).hexdigest(),
                  "locks": bootstrap.journal.repository_locks.paths([str(self.project)], write=False),
                  "policy_contract": None, "deadline": config["bootstrap_deadline_at"]}
        observed = {"status": "finished", "intent": intent, "result": {"exit_code": 0, "stdout_sha256": "0" * 64}}
        with patch.object(bootstrap.journal, "inspect", side_effect=lambda _, name: observed if name == "bootstrap-1" else {"status": "absent"}):
            result = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("uncertain", result["status"])
        self.assertEqual("bootstrap-1", result["phase_id"])
        self.assertTrue(result["reconciliation_required"])
        self.assertIn("output requires reconciliation", result["reason"])

    def legacy_config(self, directory):
        path = directory / "bootstrap-config.json"
        config = json.loads(path.read_text())
        config.pop("target_receipt_protocol", None)
        path.write_text(json.dumps(config))
        return config

    def args(self):
        run = self.project / "plans/.fix-runs/automatic"
        repositories = [{"id": "api", "path": str(self.repo)}]
        policy = {"read_excludes": {}, "inherited_read_policy": None}
        return (self.project, "fix", run, "Fix original scenario", "Run autonomously",
                (self.now - timedelta(minutes=1)).isoformat(), repositories, policy, "codex", str(self.executable))

    def test_invalid_deadline_keeps_live_operation_observable(self):
        args = self.args()
        with patch.object(bootstrap.journal, "start_worker", return_value=None):
            first = bootstrap.advance(*args)
        directory = Path(first["bootstrap_dir"])
        path = directory / "bootstrap-config.json"
        config = json.loads(path.read_text())
        config["bootstrap_deadline_at"] = "invalid"
        path.write_text(json.dumps(config))
        for observed, action in (({"status": "running"}, "observe"),
                                 ({"status": "uncertain", "process": {"status": "unconfirmed"}}, "observe"),
                                 ({"status": "absent"}, "inspect-evidence")):
            with self.subTest(observed=observed), patch.object(bootstrap.journal, "inspect", return_value=observed):
                status = bootstrap.status(self.project, directory, args[6], args[7])
                diagnostic = supervisor.load("status_diagnosis").attach(status)["diagnosis"]
                self.assertEqual(action, diagnostic["next_action"])
                self.assertIn("deadline_error", diagnostic)

    def test_invalid_deadline_observes_real_held_bootstrap_lock(self):
        args = self.args()
        with patch.object(bootstrap.journal, "start_worker", return_value=None):
            first = bootstrap.advance(*args)
        directory = Path(first["bootstrap_dir"])
        path = directory / "bootstrap-config.json"
        config = json.loads(path.read_text())
        with (directory / "bootstrap-2.lock").open("w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            result = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("running", result["status"])
        path.write_text(json.dumps({**config, "bootstrap_deadline_at": "invalid"}))
        with (directory / "bootstrap-1.lock").open("w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            result = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("running", result["status"])
        self.assertEqual("observe", supervisor.load("status_diagnosis").attach(result)["diagnosis"]["next_action"])
        (directory / "bootstrap-1-intent.json").write_text("{")
        with (directory / "bootstrap-2.lock").open("w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            result = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("running", result["status"])
        self.assertEqual("bootstrap-1", result["unresolved_operations"][0]["operation"])
        diagnostic = supervisor.load("status_diagnosis").attach(result)["diagnosis"]
        self.assertEqual("bootstrap-2", diagnostic["operation"])
        self.assertEqual("bootstrap-1", diagnostic["evidence"]["unresolved_operations"][0]["operation"])

    def test_invalid_binding_rejoins_controller_only_from_bound_response(self):
        args = self.args()
        with patch.object(bootstrap.journal, "start_worker", return_value=None):
            first = bootstrap.advance(*args)
        directory = Path(first["bootstrap_dir"])
        config_path = directory / "bootstrap-config.json"
        original = self.legacy_config(directory)
        payload = json.dumps(original, sort_keys=True, ensure_ascii=True)
        argv = [sys.executable, "-I", "-B", str(Path(bootstrap.__file__).resolve()), "--worker"]
        locks = bootstrap.journal.repository_locks.paths([str(self.project)], write=False)
        intent = {"argv": argv, "cwd": str(self.project), "stdin_sha256": hashlib.sha256(payload.encode()).hexdigest(),
                  "locks": locks, "policy_contract": None, "deadline": original["bootstrap_deadline_at"]}
        raw = json.dumps({"status": "running", "contract_path": str(args[2] / "contract.json")}).encode()
        (directory / "bootstrap-1-stdout").write_bytes(raw)
        observed = {"status": "finished", "intent": intent,
                    "result": {"exit_code": 0, "stdout_sha256": hashlib.sha256(raw).hexdigest()}}
        config_path.write_text(json.dumps({**original, "bootstrap_deadline_at": "invalid"}))
        for controller_status, action in (("running", "observe"), ("completed", "none")):
            current = {"status": controller_status, "contract_path": str(args[2] / "contract.json")}
            with self.subTest(controller_status=controller_status), \
                 patch.object(bootstrap.journal, "inspect", side_effect=lambda _, identifier: observed if identifier == "bootstrap-1" else {"status": "absent"}), \
                 patch.object(bootstrap, "controller_result", return_value=current) as controller:
                result = bootstrap.status(self.project, directory, args[6], args[7])
                diagnostic = supervisor.load("status_diagnosis").attach(result)["diagnosis"]
                self.assertEqual(controller_status, result["status"])
                self.assertEqual(action, diagnostic["next_action"])
                self.assertIn("deadline_audit_error", diagnostic)
                controller.assert_called_once()
        observed["intent"] = {**intent, "stdin_sha256": "0" * 64}
        with patch.object(bootstrap.journal, "inspect", return_value=observed), \
             patch.object(bootstrap, "controller_result") as controller:
            result = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("uncertain", result["status"])
        controller.assert_not_called()
        observed["intent"] = intent
        def earlier_finished_later_running(_, identifier):
            return observed if identifier == "bootstrap-1" else {"status": "running"} if identifier == "bootstrap-2" else {"status": "absent"}
        with patch.object(bootstrap.journal, "inspect", side_effect=earlier_finished_later_running), \
             patch.object(bootstrap, "controller_result", return_value={"status": "completed"}):
            result = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("running", result["status"])
        def earlier_finished_later_unverified(_, identifier):
            if identifier == "bootstrap-1":
                return observed
            if identifier == "bootstrap-2":
                return {"status": "uncertain", "process": {"status": "exited"}}
            return {"status": "absent"}
        with patch.object(bootstrap.journal, "inspect", side_effect=earlier_finished_later_unverified), \
             patch.object(bootstrap, "controller_result", return_value={"status": "completed"}):
            result = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("uncertain", result["status"])
        self.assertEqual("bootstrap-2", result["unresolved_operations"][0]["operation"])

        def malformed_earlier_later_running(_, identifier):
            if identifier == "bootstrap-1":
                raise ValueError("malformed operation evidence")
            return {"status": "running"} if identifier == "bootstrap-2" else {"status": "absent"}
        with patch.object(bootstrap.journal, "inspect", side_effect=malformed_earlier_later_running):
            result = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("running", result["status"])
        self.assertIn("malformed operation evidence", result["unresolved_operations"][0]["error"])
        def uncertain_earlier_later_running(_, identifier):
            if identifier == "bootstrap-1":
                return {"status": "uncertain", "process": {"status": "unconfirmed"}}
            return {"status": "running"} if identifier == "bootstrap-2" else {"status": "absent"}
        with patch.object(bootstrap.journal, "inspect", side_effect=uncertain_earlier_later_running):
            result = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("running", result["status"])
        self.assertEqual("bootstrap-1", result["unresolved_operations"][0]["operation"])
        with patch.object(bootstrap.journal, "inspect", side_effect=ValueError("malformed operation evidence")):
            result = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("uncertain", result["status"])
        self.assertIn("malformed operation evidence", result["unresolved_operations"][0]["error"])
        shifted = {**original, "bootstrap_started_at": (bootstrap.journal.parse_deadline(original["bootstrap_started_at"]) - timedelta(hours=1)).isoformat(),
                   "bootstrap_deadline_at": (bootstrap.journal.parse_deadline(original["bootstrap_deadline_at"]) - timedelta(hours=1)).isoformat()}
        config_path.write_text(json.dumps(shifted))
        with patch.object(bootstrap.journal, "inspect", side_effect=lambda _, identifier: observed if identifier == "bootstrap-1" else {"status": "absent"}), \
             patch.object(bootstrap, "controller_result", return_value={"status": "completed"}), \
             patch.object(bootstrap.journal, "start_worker", side_effect=AssertionError("unexpected retry")):
            result = bootstrap.status(self.project, directory, args[6], args[7])
            resumed = bootstrap.advance(*args)
        self.assertEqual("completed", result["status"])
        self.assertIn("deadline_audit_error", result)
        self.assertEqual(result, resumed)
        failed = {**observed, "result": {**observed["result"], "exit_code": 1}}
        (directory / "bootstrap-2-stdout").write_bytes(raw)
        def failed_then_completed(_, identifier):
            return failed if identifier == "bootstrap-1" else observed if identifier == "bootstrap-2" else {"status": "absent"}
        with patch.object(bootstrap.journal, "inspect", side_effect=failed_then_completed), \
             patch.object(bootstrap, "controller_result", return_value={"status": "running"}):
            result = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("running", result["status"])
        launch = directory / "bootstrap-3-worker-request.json"
        launch.write_text("{}")
        with patch.object(bootstrap.journal, "inspect", side_effect=failed_then_completed), \
             patch.object(bootstrap, "controller_result", return_value={"status": "completed"}):
            result = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("uncertain", result["status"])
        self.assertEqual({"bootstrap-1", "bootstrap-3"},
                         {item["operation"] for item in result["unresolved_operations"]})
        self.assertEqual("observe", supervisor.load("status_diagnosis").attach(result)["diagnosis"]["next_action"])

    def test_invalid_binding_audits_real_retry_artifacts(self):
        args = self.args()
        with patch.object(bootstrap.journal, "start_worker", return_value=None):
            first = bootstrap.advance(*args)
        directory = Path(first["bootstrap_dir"])
        config_path = directory / "bootstrap-config.json"
        config = self.legacy_config(directory)
        payload = json.dumps(config, sort_keys=True, ensure_ascii=True)
        argv = [sys.executable, "-I", "-B", str(Path(bootstrap.__file__).resolve()), "--worker"]
        locks = bootstrap.journal.repository_locks.paths([str(self.project)], write=False)
        response = json.dumps({"status": "running", "contract_path": str(args[2] / "contract.json")}).encode()
        for number, exit_code, stdout in ((1, 1, b"failed"), (2, 0, response)):
            identifier = "bootstrap-" + str(number)
            intent_path = directory / (identifier + "-intent.json")
            bootstrap.journal.publish(intent_path, {"schema_version": 1, "id": identifier, "argv": argv,
                "cwd": str(self.project), "stdin_sha256": hashlib.sha256(payload.encode()).hexdigest(),
                "locks": locks, "policy_contract": None, "deadline": config["bootstrap_deadline_at"]})
            (directory / (identifier + "-stdout")).write_bytes(stdout)
            (directory / (identifier + "-stderr")).write_bytes(b"")
            bootstrap.journal.publish(directory / (identifier + "-result.json"), {
                "schema_version": 1, "id": identifier, "intent_sha256": bootstrap.journal.file_sha256(intent_path),
                "exit_code": exit_code, "stdout_sha256": hashlib.sha256(stdout).hexdigest(),
                "stderr_sha256": hashlib.sha256(b"").hexdigest()})
        with (directory / "bootstrap-3.lock").open("w") as held, \
             patch.object(bootstrap, "controller_result", return_value={"status": "completed"}), \
             patch.object(bootstrap.journal, "start_worker", side_effect=AssertionError("unexpected retry")):
            fcntl.flock(held, fcntl.LOCK_EX)
            result = bootstrap.status(self.project, directory, args[6], args[7])
            resumed = bootstrap.advance(*args)
        self.assertEqual("running", result["status"])
        self.assertEqual("bootstrap-3", result["phase_id"])
        self.assertEqual(result, resumed)
        first_result = directory / "bootstrap-1-result.json"
        saved_result = first_result.read_bytes()
        first_result.unlink()
        first_output = json.dumps({"status": "running", "contract_path": str(args[2].parent / "other/contract.json")}).encode()
        (directory / "bootstrap-1-stdout").write_bytes(first_output)
        process_path = directory / "bootstrap-1-process.json"
        bootstrap.journal.publish(process_path, {"schema_version": 1, "id": "bootstrap-1", "group": 123,
            "intent_sha256": bootstrap.journal.file_sha256(directory / "bootstrap-1-intent.json")})
        end_path = directory / "bootstrap-1-process-end.json"
        bootstrap.journal.publish(end_path, {"schema_version": 1, "id": "bootstrap-1", "group": 123,
            "start_sha256": bootstrap.journal.file_sha256(process_path),
            "stdout_sha256": hashlib.sha256(first_output).hexdigest(), "stderr_sha256": hashlib.sha256(b"").hexdigest()})
        with patch.object(bootstrap, "controller_result", side_effect=lambda _, __, recorded, ___:
                          {"status": "completed", "contract_path": recorded["contract_path"]}), \
             patch.object(bootstrap.journal, "start_worker", side_effect=AssertionError("unexpected retry")):
            result = bootstrap.status(self.project, directory, args[6], args[7])
            resumed = bootstrap.advance(*args)
        self.assertEqual("uncertain", result["status"])
        self.assertIn("Conflicting", result["reason"])
        self.assertEqual(result, resumed)
        diagnostic = supervisor.load("status_diagnosis").attach(result)["diagnosis"]
        self.assertEqual("inspect-evidence", diagnostic["next_action"])
        self.assertEqual(2, len(diagnostic["evidence"]["controller_observations"]))
        def uncertain_controller(_, __, recorded, ___):
            if "/other/" in recorded["contract_path"]:
                return {"status": "uncertain", "contract_path": recorded["contract_path"], "last_result": {
                    "status": "running", "stage": "gates", "repo": "api", "phase_id": "gate-1"}}
            return {"status": "completed", "contract_path": recorded["contract_path"]}
        with patch.object(bootstrap, "controller_result", side_effect=uncertain_controller), \
             patch.object(bootstrap.journal, "start_worker", side_effect=AssertionError("unexpected retry")):
            conflict = bootstrap.status(self.project, directory, args[6], args[7])
            joined = bootstrap.advance(*args)
        self.assertEqual("uncertain", conflict["status"], conflict)
        self.assertEqual(conflict, joined)
        diagnostic = supervisor.load("status_diagnosis").attach(conflict)["diagnosis"]
        self.assertEqual("observe", diagnostic["next_action"])
        controller = next(item for item in diagnostic["active_operations"] if item.get("bootstrap_operation") == "bootstrap-1")
        self.assertEqual("gate-1", controller["operation"])
        self.assertEqual({"stage": "gates", "repo": "api", "phase_id": "gate-1"}, controller["scope"])
        with patch.object(bootstrap, "controller_result", side_effect=lambda _, __, recorded, ___:
                          {"status": "running" if "/other/" in recorded["contract_path"] else "completed",
                           "contract_path": recorded["contract_path"]}):
            active = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("running", active["status"])
        self.assertIn("Conflicting", active["reason"])
        self.assertEqual(2, len(active["controller_observations"]))
        third_intent = directory / "bootstrap-3-intent.json"
        bootstrap.journal.publish(third_intent, {"schema_version": 1, "id": "bootstrap-3", "argv": argv,
            "cwd": str(self.project), "stdin_sha256": hashlib.sha256(payload.encode()).hexdigest(),
            "locks": locks, "policy_contract": None, "deadline": config["bootstrap_deadline_at"]})
        with patch.object(bootstrap, "controller_result", side_effect=lambda _, __, recorded, ___:
                          {"status": "completed", "contract_path": recorded["contract_path"]}):
            result = bootstrap.status(self.project, directory, args[6], args[7])
        diagnostic = supervisor.load("status_diagnosis").attach(result)["diagnosis"]
        self.assertEqual("observe", diagnostic["next_action"])
        self.assertEqual("bootstrap-3", diagnostic["evidence"]["unresolved_operations"][0]["operation"])
        third_intent.unlink()
        process_path.unlink()
        end_path.unlink()
        (directory / "bootstrap-1-stdout").write_bytes(b"failed")
        first_result.write_bytes(saved_result)
        config_path.write_text(json.dumps({**config, "bootstrap_deadline_at": "invalid"}))
        with patch.object(bootstrap, "controller_result", return_value={"status": "completed"}):
            recovered = bootstrap.status(self.project, directory, args[6], args[7])
            self.assertEqual("uncertain", recovered["status"])
            self.assertEqual("completed", recovered["controller_observations"][0]["controller"]["status"])
            (directory / "bootstrap-3-worker-request.json").write_text("{}")
            result = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("uncertain", result["status"])
        self.assertEqual({"bootstrap-1", "bootstrap-3"},
                         {item["operation"] for item in result["unresolved_operations"]})
        with patch.object(bootstrap, "controller_result", return_value={"status": "running"}):
            result = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("running", result["status"])
        self.assertEqual({"bootstrap-1", "bootstrap-3"},
                         {item["operation"] for item in result["unresolved_operations"]})
        with patch.object(bootstrap, "controller_result", return_value={"status": "uncertain"}):
            result = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("uncertain", result["status"])
        self.assertEqual("observe", supervisor.load("status_diagnosis").attach(result)["diagnosis"]["next_action"])
        self.assertEqual({"bootstrap-1", "bootstrap-3"},
                         {item["operation"] for item in result["unresolved_operations"]})
        (directory / "bootstrap-3-worker-request.json").unlink()
        for suffix in ("-intent.json", "-result.json", "-stdout", "-stderr"):
            (directory / ("bootstrap-1" + suffix)).unlink()
        with patch.object(bootstrap, "controller_result", return_value={"status": "completed"}):
            result = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("uncertain", result["status"])
        self.assertEqual("bootstrap-1", result["unresolved_operations"][0]["operation"])
        self.assertIn("missing", result["unresolved_operations"][0]["error"])
        (directory / "bootstrap-2-intent.json").unlink()
        config_path.write_text(json.dumps(config))
        with patch.object(bootstrap.journal, "start_worker", side_effect=AssertionError("unexpected retry")):
            result = bootstrap.advance(*args)
        self.assertEqual("uncertain", result["status"])
        self.assertEqual("bootstrap-2", result["unresolved_operations"][-1]["operation"])
        self.assertIn("no intent", result["unresolved_operations"][-1]["error"])
        for suffix in ("-result.json", "-stdout", "-stderr"):
            (directory / ("bootstrap-2" + suffix)).unlink()
        (directory / "bootstrap-1-stdout").write_bytes(b"orphaned output")
        with patch.object(bootstrap.journal, "start_worker", side_effect=AssertionError("unexpected retry")):
            result = bootstrap.advance(*args)
        self.assertEqual("uncertain", result["status"])
        self.assertIn("no intent", result["unresolved_operations"][0]["error"])

    def test_incomplete_or_inconsistent_bootstrap_binding_cannot_suggest_retry(self):
        args = self.args()
        with patch.object(bootstrap.journal, "start_worker", return_value=None):
            first = bootstrap.advance(*args)
        directory = Path(first["bootstrap_dir"])
        path = directory / "bootstrap-config.json"
        original = json.loads(path.read_text())
        missing = {key: value for key, value in original.items() if key != "bootstrap_deadline_at"}
        inconsistent = {**original, "bootstrap_deadline_at": original["bootstrap_started_at"]}
        missing_both = {key: value for key, value in original.items()
                        if key not in {"bootstrap_started_at", "bootstrap_deadline_at"}}
        for config in (missing, inconsistent, missing_both):
            path.write_text(json.dumps(config))
            with self.subTest(config=config), patch.object(bootstrap.journal, "inspect", return_value={"status": "absent"}):
                result = bootstrap.status(self.project, directory, args[6], args[7])
                diagnostic = supervisor.load("status_diagnosis").attach(result)["diagnosis"]
                self.assertEqual("uncertain", result["status"])
                self.assertEqual("inspect-evidence", diagnostic["next_action"])
                self.assertIn("deadline_audit_error", diagnostic)
                with patch.object(bootstrap.journal, "start_worker", side_effect=AssertionError("unexpected retry")):
                    resumed = bootstrap.advance(*args)
                self.assertEqual("uncertain", resumed["status"])

    def test_legacy_bootstrap_without_deadline_requires_matching_launch(self):
        args = self.args()
        with patch.object(bootstrap.journal, "start_worker", return_value=None):
            first = bootstrap.advance(*args)
        directory = Path(first["bootstrap_dir"])
        path = directory / "bootstrap-config.json"
        config = {key: value for key, value in json.loads(path.read_text()).items()
                  if key not in {"bootstrap_started_at", "bootstrap_deadline_at"}}
        path.write_text(json.dumps(config))
        payload = json.dumps(config, sort_keys=True, ensure_ascii=True)
        argv = [sys.executable, "-I", "-B", str(Path(bootstrap.__file__).resolve()), "--worker"]
        locks = bootstrap.journal.repository_locks.paths([str(self.project)], write=False)
        launch = {"schema_version": 1, "id": "bootstrap-1", "argv": argv, "cwd": str(self.project),
                  "stdin_sha256": hashlib.sha256(payload.encode()).hexdigest(), "locks": locks, "policy_contract": None}
        (directory / "bootstrap-1-worker-request.json").write_text(json.dumps(launch))
        with patch.object(bootstrap.journal, "inspect", return_value={"status": "absent"}):
            result = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("uncertain", result["status"])
        self.assertEqual("observe", supervisor.load("status_diagnosis").attach(result)["diagnosis"]["next_action"])
        start = self.now - timedelta(days=2)
        config.update(bootstrap_started_at=start.isoformat(), bootstrap_deadline_at=(start + timedelta(days=1)).isoformat())
        (directory / "bootstrap-config.json").write_text(json.dumps(config))
        result = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("uncertain", result["status"])
        diagnostic = supervisor.load("status_diagnosis").attach(result)["diagnosis"]
        self.assertTrue(diagnostic["deadline_expired"])
        self.assertEqual("observe", diagnostic["next_action"])
        with patch.object(bootstrap.journal, "start_worker", side_effect=AssertionError("unexpected retry")):
            self.assertEqual(result, bootstrap.advance(*args))

    def test_bootstrap_status_preserves_response_and_config_deadlines(self):
        args = self.args()
        with patch.object(bootstrap.journal, "start_worker", return_value=None):
            first = bootstrap.advance(*args)
        directory = Path(first["bootstrap_dir"])
        config = json.loads((directory / "bootstrap-config.json").read_text())
        payload = json.dumps(config, sort_keys=True, ensure_ascii=True)
        argv = [sys.executable, "-I", "-B", str(Path(bootstrap.__file__).resolve()), "--worker"]
        locks = bootstrap.journal.repository_locks.paths([str(self.project)], write=False)
        intent = {"argv": argv, "cwd": str(self.project), "stdin_sha256": hashlib.sha256(payload.encode()).hexdigest(),
                  "locks": locks, "policy_contract": None, "deadline": config["bootstrap_deadline_at"]}
        raw = (json.dumps({"status": "interrupted", "deadline_at": "2000-01-01T00:00:00Z"}) + "\n").encode()
        (directory / "bootstrap-1-stdout").write_bytes(raw)
        observed = {"status": "finished", "intent": intent,
                    "result": {"exit_code": 0, "stdout_sha256": hashlib.sha256(raw).hexdigest()}}
        with patch.object(bootstrap.journal, "inspect", side_effect=lambda _, identifier: observed if identifier == "bootstrap-1" else {"status": "absent"}):
            result = bootstrap.status(self.project, directory, args[6], args[7])
        diagnostic = supervisor.load("status_diagnosis").attach(result)["diagnosis"]
        self.assertEqual(config["bootstrap_deadline_at"], result["bootstrap_deadline_at"])
        self.assertEqual("2000-01-01T00:00:00Z", result["deadline_at"])
        self.assertEqual("inspect-evidence", diagnostic["next_action"])

    def test_expired_finished_bootstrap_does_not_suggest_repeat(self):
        args = self.args()
        with patch.object(bootstrap.journal, "start_worker", return_value=None):
            first = bootstrap.advance(*args)
        directory = Path(first["bootstrap_dir"])
        config_path = directory / "bootstrap-config.json"
        config = json.loads(config_path.read_text())
        started = self.now - timedelta(days=2)
        config.update(bootstrap_started_at=started.isoformat(),
                      bootstrap_deadline_at=(started + timedelta(days=1)).isoformat())
        config_path.write_text(json.dumps(config))
        payload = json.dumps(config, sort_keys=True, ensure_ascii=True)
        argv = [sys.executable, "-I", "-B", str(Path(bootstrap.__file__).resolve()), "--worker"]
        intent = {"argv": argv, "cwd": str(self.project), "stdin_sha256": hashlib.sha256(payload.encode()).hexdigest(),
                  "locks": bootstrap.journal.repository_locks.paths([str(self.project)], write=False),
                  "policy_contract": None, "deadline": config["bootstrap_deadline_at"]}
        raw = (json.dumps({"status": "interrupted"}) + "\n").encode()
        (directory / "bootstrap-1-stdout").write_bytes(raw)
        observed = {"status": "finished", "intent": intent,
                    "result": {"exit_code": 0, "stdout_sha256": hashlib.sha256(raw).hexdigest()}}
        with patch.object(bootstrap.journal, "inspect", side_effect=lambda _, identifier: observed if identifier == "bootstrap-1" else {"status": "absent"}), \
             patch.object(bootstrap.journal, "start_worker", side_effect=AssertionError("unexpected retry")):
            result = bootstrap.advance(*args)
        diagnostic = supervisor.load("status_diagnosis").attach(result)["diagnosis"]
        self.assertEqual(config["bootstrap_deadline_at"], result["bootstrap_deadline_at"])
        self.assertEqual("inspect-evidence", diagnostic["next_action"])

    def test_preintent_failure_retires_once_and_retries_without_resetting_identity(self):
        args = self.args()
        launched = []
        def failed_worker(directory, identifier, argv, cwd, stdin=None, locks=None, *, policy_contract=None, deadline=None):
            if identifier == "bootstrap-1" and identifier in launched:
                return None
            launched.append(identifier)
            launch = {"schema_version": 1, "id": identifier, "argv": argv, "cwd": str(cwd),
                      "stdin_sha256": hashlib.sha256(stdin.encode()).hexdigest(), "locks": locks,
                      "policy_contract": policy_contract, "deadline": deadline}
            (directory / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
            (directory / (identifier + ".lock")).touch()
            if identifier == "bootstrap-1":
                (directory / (identifier + "-worker-stderr")).write_text("failed before intent")
            return None
        with patch.object(bootstrap.journal, "start_worker", side_effect=failed_worker):
            first = bootstrap.advance(*args)
            directory = Path(first["bootstrap_dir"])
            (directory / "bootstrap-1.lock").touch()
            status = bootstrap.status(self.project, directory, args[6], args[7])
            self.assertEqual("interrupted", status["status"], status)
            self.assertEqual("repeat-auto", supervisor.load("status_diagnosis").attach(status)["diagnosis"]["next_action"])
            config = json.loads((directory / "bootstrap-config.json").read_text())
            self.assertEqual(config["bootstrap_deadline_at"], status["bootstrap_deadline_at"])
            self.assertFalse((directory / "bootstrap-1-worker-retired.json").exists())
            lock = directory / "bootstrap-1.lock"
            with lock.open("w") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX)
                self.assertEqual("running", bootstrap.advance(*args)["status"])
                self.assertFalse((directory / "bootstrap-1-worker-retired.json").exists())
            self.assertEqual("running", bootstrap.advance(*args)["status"])
            self.assertTrue((directory / "bootstrap-1-worker-retired.json").is_file())
        self.assertEqual(["bootstrap-1", "bootstrap-2"], launched)
        self.assertEqual(first["bootstrap_dir"], bootstrap.status(self.project, directory, args[6], args[7])["bootstrap_dir"])
        launch = json.loads((directory / "bootstrap-1-worker-request.json").read_text())
        config = json.loads((directory / "bootstrap-config.json").read_text())
        payload = json.dumps(config, sort_keys=True, ensure_ascii=True)
        with self.assertRaisesRegex(ValueError, "already been retired"):
            bootstrap.journal.start_worker(directory, "bootstrap-1", launch["argv"], self.project, payload,
                                           locks=launch["locks"], deadline=launch["deadline"])
        (directory / "bootstrap-1-worker-stderr").write_text("tampered")
        status = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertIn("retry evidence changed", status["unresolved_operations"][0]["error"])
        self.assertFalse(args[2].exists())

    def test_preintent_failures_consume_bounded_attempts(self):
        args = self.args()
        def failed_worker(directory, identifier, argv, cwd, stdin=None, locks=None, *, policy_contract=None, deadline=None):
            launch = {"schema_version": 1, "id": identifier, "argv": argv, "cwd": str(cwd),
                      "stdin_sha256": hashlib.sha256(stdin.encode()).hexdigest(), "locks": locks,
                      "policy_contract": policy_contract, "deadline": deadline}
            (directory / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
            (directory / (identifier + ".lock")).touch()
            (directory / (identifier + "-worker-stderr")).write_text("failed before intent")
            return None
        result = {"status": "running"}
        with patch.object(bootstrap.journal, "start_worker", side_effect=failed_worker) as starts:
            for _ in range(10):
                result = bootstrap.advance(*args)
                if result["status"] == "blocked":
                    break
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("Bootstrap technical retry limit reached", result["reason"])
        self.assertEqual(4, starts.call_count)
        self.assertFalse(args[2].exists())

    def test_missing_launch_evidence_is_not_assumed_safe_to_retry(self):
        args = self.args()
        with patch.object(bootstrap.journal, "start_worker", return_value=None) as starts:
            first = bootstrap.advance(*args)
            directory = Path(first["bootstrap_dir"])
            (directory / "bootstrap-1-worker-stderr").write_text("failed before intent")
            observed = bootstrap.status(self.project, directory, args[6], args[7])
            self.assertEqual("uncertain", observed["status"])
            diagnostic = supervisor.load("status_diagnosis").attach(observed)["diagnosis"]
            self.assertEqual("observe", diagnostic["next_action"])
            self.assertEqual("bootstrap-1", diagnostic["active_operations"][0]["operation"])
            result = bootstrap.advance(*args)
        self.assertEqual("uncertain", result["status"], result)
        self.assertEqual("observe", supervisor.load("status_diagnosis").attach(result)["diagnosis"]["next_action"])
        self.assertEqual(1, starts.call_count)
        self.assertFalse((directory / "bootstrap-1-worker-retired.json").exists())
        self.assertFalse(args[2].exists())
        with (directory / "bootstrap-1.lock").open("w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.assertEqual("running", bootstrap.status(self.project, directory, args[6], args[7])["status"])

    def test_worker_launch_without_terminal_evidence_is_not_repeated(self):
        args = self.args()
        with patch.object(bootstrap.journal, "start_worker", return_value=None):
            first = bootstrap.advance(*args)
        directory = Path(first["bootstrap_dir"])
        config = json.loads((directory / "bootstrap-config.json").read_text())
        payload = json.dumps(config, sort_keys=True, ensure_ascii=True)
        argv = [sys.executable, "-I", "-B", str(Path(bootstrap.__file__).resolve()), "--worker"]
        bootstrap.journal.publish(directory / "bootstrap-1-worker-request.json", {
            "schema_version": 1, "id": "bootstrap-1", "argv": argv, "cwd": str(self.project),
            "stdin_sha256": hashlib.sha256(payload.encode()).hexdigest(),
            "locks": bootstrap.journal.repository_locks.paths([str(self.project)], write=False),
            "policy_contract": None, "deadline": config["bootstrap_deadline_at"]})
        with patch.object(bootstrap.journal, "start_worker", side_effect=AssertionError("unexpected retry")):
            result = bootstrap.advance(*args)
        self.assertEqual("uncertain", result["status"])
        self.assertEqual("observe", supervisor.load("status_diagnosis").attach(result)["diagnosis"]["next_action"])

        (directory / "bootstrap-1-worker-stderr").write_text("failed before intent")
        with patch.object(bootstrap.journal, "start_worker", side_effect=AssertionError("unexpected retry")):
            self.assertEqual("uncertain", bootstrap.advance(*args)["status"])
        self.assertFalse((directory / "bootstrap-1.lock").exists())

    def test_rejoining_running_worker_uses_its_recorded_interpreter(self):
        args = self.args()
        def create_launch(directory, identifier, argv, cwd, stdin=None, locks=None, *, policy_contract=None, deadline=None):
            launch = {"schema_version": 1, "id": identifier, "argv": ["/prior/python", *argv[1:]], "cwd": str(cwd),
                      "stdin_sha256": hashlib.sha256(stdin.encode()).hexdigest(), "locks": locks,
                      "policy_contract": policy_contract, "deadline": deadline}
            (directory / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
            return None
        with patch.object(bootstrap.journal, "start_worker", side_effect=create_launch) as starts:
            first = bootstrap.advance(*args)
            directory = Path(first["bootstrap_dir"])
            with (directory / "bootstrap-1.lock").open("w") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX)
                self.assertEqual("running", bootstrap.advance(*args)["status"])
            self.assertEqual(1, starts.call_count)
        self.assertFalse(args[2].exists())

    def test_failed_bootstrap_is_not_retried_when_controller_may_have_started(self):
        args = self.args()
        with patch.object(bootstrap.journal, "start_worker", return_value=None):
            first = bootstrap.advance(*args)
        directory = Path(first["bootstrap_dir"])
        config = self.legacy_config(directory)
        payload = json.dumps(config, sort_keys=True, ensure_ascii=True)
        argv = ["/prior/python", "-I", "-B", str(Path(bootstrap.__file__).resolve()), "--worker"]
        observed = {"status": "finished", "intent": {"argv": argv, "cwd": str(self.project),
            "stdin_sha256": hashlib.sha256(payload.encode()).hexdigest(),
            "locks": bootstrap.journal.repository_locks.paths([str(self.project)], write=False),
            "policy_contract": None, "deadline": config["bootstrap_deadline_at"]}, "result": {"exit_code": 1}}
        with patch.object(bootstrap.journal, "inspect", side_effect=lambda _, identifier: observed if identifier == "bootstrap-1" else {"status": "absent"}), \
             patch.object(bootstrap.journal, "start_worker", return_value=None) as start:
            result = bootstrap.advance(*args)
        self.assertEqual("uncertain", result["status"])
        self.assertIn("may have started a controller", result["reason"])
        self.assertTrue(result["reconciliation_required"])
        self.assertEqual("bootstrap-1", result["phase_id"])
        self.assertEqual("inspect-evidence", supervisor.load("status_diagnosis").attach(result)["diagnosis"]["next_action"])
        start.assert_not_called()
        response = json.dumps({"status": "running", "contract_path": str(args[2] / "contract.json")}).encode()
        (directory / "bootstrap-1-stdout").write_bytes(response)
        observed["result"]["stdout_sha256"] = hashlib.sha256(response).hexdigest()
        with patch.object(bootstrap.journal, "inspect", side_effect=lambda _, identifier: observed if identifier == "bootstrap-1" else {"status": "absent"}), \
             patch.object(bootstrap, "controller_result", return_value={"status": "running", "contract_path": str(args[2] / "contract.json")}), \
             patch.object(bootstrap.journal, "start_worker", side_effect=AssertionError("unexpected retry")):
            recovered = bootstrap.status(self.project, directory, args[6], args[7])
            joined = bootstrap.advance(*args)
        self.assertEqual("running", recovered["status"])
        self.assertEqual("bootstrap-1", recovered["unresolved_operations"][0]["operation"])
        self.assertEqual("observe", supervisor.load("status_diagnosis").attach(recovered)["diagnosis"]["next_action"])
        self.assertEqual(recovered, joined)

    def test_receipt_write_failure_stops_before_controller_control(self):
        project, workflow_name, run, request, authorization, approved, repositories, policy, host, executable = self.args()
        context = bootstrap.planner.context_module.build(project, workflow_name, request, repositories, policy)
        config = {"schema_version": 1, "project": str(project), "workflow": workflow_name, "run_dir": str(run),
                  "request": request, "authorization": authorization, "approved_at": approved,
                  "repositories": repositories, "read_policy": policy, "plan_path": None,
                  "context_sha256": bootstrap.state.digest(context), "host": host, "executable": executable,
                  "target_receipt_protocol": 1}
        run.mkdir(parents=True)
        contract = run / "contract.json"
        contract.write_text("{}")
        prepared = {"status": "prepared", "contract_path": str(contract), "contract_sha256": hashlib.sha256(b"{}").hexdigest()}
        dispatch = []
        def fake_main(_, *, prepared_callback):
            prepared_callback(prepared)
            dispatch.append("controller")
            return {"status": "blocked"}
        runner = SimpleNamespace(main=fake_main)
        original_load = bootstrap.load
        def load(name, path=None):
            return runner if name == "runner" else original_load(name, path)
        class FailedOutput(io.StringIO):
            def write(self, _):
                raise OSError("stdout unavailable")
        with patch.object(bootstrap, "load", side_effect=load), patch.object(bootstrap.sys, "stdout", FailedOutput()):
            result = bootstrap.worker(config)
        self.assertEqual("blocked", result["status"])
        self.assertIn("stdout unavailable", result["reason"])
        self.assertEqual([], dispatch)

    def test_receipt_rejects_adoption_that_loses_request_read_exclusions(self):
        project, workflow_name, run, request, authorization, approved, repositories, policy, host, executable = self.args()
        policy["read_excludes"] = {"api": ["private"]}
        context = bootstrap.planner.context_module.build(project, workflow_name, request, repositories, policy)
        config = {"schema_version": 1, "project": str(project), "workflow": workflow_name, "run_dir": str(run),
                  "request": request, "authorization": authorization, "approved_at": approved,
                  "repositories": repositories, "read_policy": policy, "plan_path": None,
                  "context_sha256": bootstrap.state.digest(context), "host": host, "executable": executable,
                  "target_receipt_protocol": 1}
        run.mkdir(parents=True)
        contract = run / "contract.json"
        contract.write_text("{}")
        prepared = {"status": "existing-run", "contract_path": str(contract), "contract_sha256": hashlib.sha256(b"{}").hexdigest()}
        dispatched = []
        def fake_main(_, *, prepared_callback):
            prepared_callback(prepared)
            dispatched.append(True)
        runner = SimpleNamespace(main=fake_main)
        original_load = bootstrap.load
        def load(name, path=None):
            return runner if name == "runner" else original_load(name, path)
        output = io.StringIO()
        with patch.object(bootstrap, "load", side_effect=load), patch.object(bootstrap.sys, "stdout", output):
            result = bootstrap.worker(config)
        self.assertEqual("blocked", result["status"])
        self.assertIn("does not retain the bootstrap read policy", result["reason"])
        self.assertEqual([], dispatched)
        self.assertEqual("", output.getvalue())

    def test_retained_policy_accepts_broader_exclusion_and_root_alias(self):
        alias = self.project / "repository-alias"
        alias.symlink_to(self.repo, target_is_directory=True)
        required = ((str(alias), ("private/secrets",)),)
        self.assertTrue(bootstrap.retains_read_policy(required, ((str(self.repo), ("private",)),)))
        self.assertFalse(bootstrap.retains_read_policy(required, ((str(self.repo), ("private/other",)),)))

    def test_legacy_bootstrap_hands_off_policy_without_emitting_receipt(self):
        project, workflow_name, run, request, authorization, approved, repositories, policy, host, executable = self.args()
        policy["read_excludes"] = {"api": ["private"]}
        context = bootstrap.planner.context_module.build(project, workflow_name, request, repositories, policy)
        config = {"schema_version": 1, "project": str(project), "workflow": workflow_name, "run_dir": str(run),
                  "request": request, "authorization": authorization, "approved_at": approved,
                  "repositories": repositories, "read_policy": policy, "plan_path": None,
                  "context_sha256": bootstrap.state.digest(context), "host": host, "executable": executable}
        run.mkdir(parents=True)
        contract = run / "contract.json"
        contract.write_text(json.dumps({"repo_paths": {"api": str(self.repo)}, "read_excludes": {"api": ["private"]}}))
        selected = {"status": "existing-run", "contract_path": str(contract),
                    "contract_sha256": hashlib.sha256(contract.read_bytes()).hexdigest()}
        handoff = []
        def fake_main(_, *, prepared_callback):
            handoff.extend(prepared_callback(selected))
            return {"status": "blocked", "reason": "fixture"}
        original_load = bootstrap.load
        def load(name, path=None):
            return SimpleNamespace(main=fake_main) if name == "runner" else original_load(name, path)
        output = io.StringIO()
        with patch.object(bootstrap, "load", side_effect=load), patch.object(bootstrap.sys, "stdout", output):
            result = bootstrap.worker(config)
        self.assertEqual("blocked", result["status"])
        self.assertIn((str(self.repo), ("private",)), handoff)
        self.assertEqual("", output.getvalue())

    def test_failed_bootstrap_history_observes_all_later_live_attempts(self):
        args = self.args()
        with patch.object(bootstrap.journal, "start_worker", return_value=None):
            first = bootstrap.advance(*args)
        directory = Path(first["bootstrap_dir"])
        config = json.loads((directory / "bootstrap-config.json").read_text())
        payload = json.dumps(config, sort_keys=True, ensure_ascii=True)
        failed = {"status": "finished", "intent": {
            "argv": [sys.executable, "-I", "-B", str(Path(bootstrap.__file__).resolve()), "--worker"],
            "cwd": str(self.project), "stdin_sha256": hashlib.sha256(payload.encode()).hexdigest(),
            "locks": bootstrap.journal.repository_locks.paths([str(self.project)], write=False),
            "policy_contract": None, "deadline": config["bootstrap_deadline_at"]}, "result": {"exit_code": 1}}
        def inspect(_, name):
            return failed if name == "bootstrap-1" else {"status": "running"} if name in {"bootstrap-2", "bootstrap-3"} else {"status": "absent"}
        with patch.object(bootstrap.journal, "inspect", side_effect=inspect), \
             patch.object(bootstrap.journal, "start_worker", side_effect=AssertionError("unexpected retry")):
            result = bootstrap.status(self.project, directory, args[6], args[7])
            resumed = bootstrap.advance(*args)
        self.assertEqual("running", result["status"])
        self.assertEqual({"bootstrap-1", "bootstrap-2", "bootstrap-3"},
                         {item["operation"] for item in result["unresolved_operations"]})
        self.assertNotIn("deadline_audit_error", result)
        self.assertEqual(result, resumed)
        def all_running(_, name):
            return {"status": "running"} if name in {"bootstrap-1", "bootstrap-2", "bootstrap-3"} else {"status": "absent"}
        with patch.object(bootstrap.journal, "inspect", side_effect=all_running), \
             patch.object(bootstrap.journal, "start_worker", side_effect=AssertionError("unexpected retry")):
            live = bootstrap.status(self.project, directory, args[6], args[7])
            joined = bootstrap.advance(*args)
        self.assertEqual("running", live["status"])
        self.assertEqual({"bootstrap-1", "bootstrap-2", "bootstrap-3"},
                         {item["operation"] for item in live["unresolved_operations"]})
        diagnostic = supervisor.load("status_diagnosis").attach(live)["diagnosis"]
        self.assertEqual("observe", diagnostic["next_action"])
        self.assertEqual({"bootstrap-1", "bootstrap-2", "bootstrap-3"},
                         {item["operation"] for item in diagnostic["active_operations"] if item["kind"] == "unresolved"})
        self.assertNotIn("deadline_audit_error", live)
        self.assertEqual(live, joined)
        altered = {**failed, "intent": {**failed["intent"], "stdin_sha256": "0" * 64}}
        def mismatched(_, name):
            return failed if name == "bootstrap-1" else altered if name == "bootstrap-2" else {"status": "absent"}
        with patch.object(bootstrap.journal, "inspect", side_effect=mismatched):
            bad = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("uncertain", bad["status"])
        self.assertIn("deadline_audit_error", bad)
        def corrupt_later(_, name):
            if name == "bootstrap-1":
                return {"status": "running"}
            if name == "bootstrap-2":
                raise ValueError("corrupt later operation")
            return {"status": "absent"}
        with patch.object(bootstrap.journal, "inspect", side_effect=corrupt_later), \
             patch.object(bootstrap.journal, "start_worker", side_effect=AssertionError("unexpected retry")):
            live = bootstrap.advance(*args)
        self.assertEqual("running", live["status"])
        self.assertTrue(any("corrupt later operation" in item.get("error", "") for item in live["unresolved_operations"]))
        def failed_then_corrupt(_, name):
            if name == "bootstrap-1":
                return failed
            if name == "bootstrap-2":
                raise ValueError("corrupt later operation")
            return {"status": "running"} if name == "bootstrap-3" else {"status": "absent"}
        with patch.object(bootstrap.journal, "inspect", side_effect=failed_then_corrupt):
            result = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("running", result["status"])
        self.assertNotIn("deadline_audit_error", result)
        self.assertTrue(any("corrupt later operation" in item.get("error", "") for item in result["unresolved_operations"]))

    def test_exited_attempt_remains_visible_past_retirements_and_corruption(self):
        args = self.args()
        with patch.object(bootstrap.journal, "start_worker", return_value=None):
            first = bootstrap.advance(*args)
        directory = Path(first["bootstrap_dir"])
        config = json.loads((directory / "bootstrap-config.json").read_text())
        payload = json.dumps(config, sort_keys=True, ensure_ascii=True)
        exited = {"status": "uncertain", "process": {"status": "exited"}, "intent": {
            "argv": [sys.executable, "-I", "-B", str(Path(bootstrap.__file__).resolve()), "--worker"],
            "cwd": str(self.project), "stdin_sha256": hashlib.sha256(payload.encode()).hexdigest(),
            "locks": bootstrap.journal.repository_locks.paths([str(self.project)], write=False),
            "policy_contract": None, "deadline": config["bootstrap_deadline_at"]}}
        for number in range(2, 5):
            marker, *_ = bootstrap.preintent_retry.paths(directory, "bootstrap-" + str(number))
            marker.touch()
        def inspect(_, name):
            return exited if name == "bootstrap-1" else {"status": "absent"}
        with patch.object(bootstrap.journal, "inspect", side_effect=inspect), \
             patch.object(bootstrap.preintent_retry, "validate", return_value=None), \
             patch.object(bootstrap, "controller_from_invalid_binding", return_value=None), \
             patch.object(bootstrap.journal, "start_worker", side_effect=AssertionError("unexpected retry")):
            result = bootstrap.status(self.project, directory, args[6], args[7])
            resumed = bootstrap.advance(*args)
        self.assertEqual("uncertain", result["status"])
        self.assertEqual("bootstrap-1", result["unresolved_operations"][0]["operation"])
        self.assertEqual(result, resumed)
        for number in (3, 4):
            bootstrap.preintent_retry.paths(directory, "bootstrap-" + str(number))[0].unlink()
        with patch.object(bootstrap.journal, "inspect", side_effect=inspect), \
             patch.object(bootstrap.preintent_retry, "validate", return_value=None), \
             patch.object(bootstrap, "controller_from_invalid_binding", return_value={"status": "running", "contract_path": "/run/contract.json"}):
            result = bootstrap.status(self.project, directory, args[6], args[7])
            resumed = bootstrap.advance(*args)
        self.assertEqual("running", result["status"])
        self.assertEqual("/run/contract.json", result["contract_path"])
        self.assertEqual(result, resumed)
        for number in (3, 4):
            bootstrap.preintent_retry.paths(directory, "bootstrap-" + str(number))[0].touch()
        with patch.object(bootstrap.journal, "inspect", side_effect=inspect), \
             patch.object(bootstrap.preintent_retry, "validate", side_effect=BlockingIOError), \
             patch.object(bootstrap, "controller_from_invalid_binding", return_value=None):
            result = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("running", result["status"])
        self.assertEqual("bootstrap-2", result["phase_id"])
        self.assertTrue(any(item["operation"] == "bootstrap-1" for item in result["unresolved_operations"]))
        def corrupted(_, name):
            if name == "bootstrap-1":
                return exited
            if name == "bootstrap-2":
                raise ValueError("corrupt later operation")
            return {"status": "running"} if name == "bootstrap-3" else {"status": "absent"}
        for number in range(2, 5):
            bootstrap.preintent_retry.paths(directory, "bootstrap-" + str(number))[0].unlink()
        with patch.object(bootstrap.journal, "inspect", side_effect=corrupted), \
             patch.object(bootstrap, "controller_from_invalid_binding", return_value=None):
            result = bootstrap.status(self.project, directory, args[6], args[7])
            resumed = bootstrap.advance(*args)
        self.assertEqual("running", result["status"])
        self.assertEqual("bootstrap-3", result["phase_id"])
        self.assertEqual(result, resumed)

    def test_second_attempt_runs_real_bootstrap_worker(self):
        args = self.args()
        self.response.write_text("not a valid proposal")
        def failed_worker(directory, identifier, argv, cwd, stdin=None, locks=None, *, policy_contract=None, deadline=None):
            launch = {"schema_version": 1, "id": identifier, "argv": argv, "cwd": str(cwd),
                      "stdin_sha256": hashlib.sha256(stdin.encode()).hexdigest(), "locks": locks,
                      "policy_contract": policy_contract, "deadline": deadline}
            (directory / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
            (directory / (identifier + ".lock")).touch()
            (directory / (identifier + "-worker-stderr")).write_text("failed before intent")
            return None
        with patch.object(bootstrap.journal, "start_worker", side_effect=failed_worker):
            first = bootstrap.advance(*args)
        directory = Path(first["bootstrap_dir"])
        result = bootstrap.advance(*args)
        self.assertEqual("running", result["status"], result)
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            observed = bootstrap.journal.inspect(directory, "bootstrap-2")
            if observed.get("status") == "finished":
                break
            time.sleep(.05)
        self.assertEqual("finished", observed["status"], observed)
        self.assertEqual(0, observed["result"]["exit_code"])
        self.assertTrue((directory / "bootstrap-1-worker-retired.json").is_file())
        self.assertEqual("absent", bootstrap.journal.inspect(directory, "bootstrap-1")["status"])
        result = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("blocked", result["status"], result)
        self.assertFalse(args[2].exists())

    def test_completed_bootstrap_response_is_recovered_after_worker_result_loss(self):
        args = self.args()
        self.response.write_text("not a valid proposal")
        first = bootstrap.advance(*args)
        directory = Path(first["bootstrap_dir"])
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            observed = bootstrap.journal.inspect(directory, "bootstrap-1")
            if observed.get("status") == "finished":
                break
            time.sleep(.05)
        self.assertEqual("finished", observed["status"], observed)
        self.assertEqual(0, observed["result"]["exit_code"])
        (directory / "bootstrap-1-result.json").unlink()
        with patch.object(bootstrap.journal, "start_worker", side_effect=AssertionError("unexpected retry")):
            status = bootstrap.status(self.project, directory, args[6], args[7])
            resumed = bootstrap.advance(*args)
        self.assertEqual("blocked", status["status"])
        self.assertEqual("Bootstrap exit status is unavailable", status["reason"])
        self.assertIsInstance(status["recovered_response"], dict)
        self.assertEqual(status, {**resumed, "bootstrap_deadline_at": status["bootstrap_deadline_at"]})
        self.assertEqual("exited", bootstrap.journal.inspect(directory, "bootstrap-1")["process"]["status"])
        self.assertFalse((directory / "bootstrap-2-intent.json").exists())
        stdout = directory / "bootstrap-1-stdout"
        stdout.write_text('{"status":')
        end_path = directory / "bootstrap-1-process-end.json"
        end = json.loads(end_path.read_text())
        end["stdout_sha256"] = hashlib.sha256(stdout.read_bytes()).hexdigest()
        end_path.write_text(json.dumps(end))
        with patch.object(bootstrap.journal, "start_worker", side_effect=AssertionError("unexpected retry")):
            incomplete = bootstrap.advance(*args)
            inspected = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("uncertain", incomplete["status"])
        self.assertTrue(incomplete["reconciliation_required"])
        self.assertEqual("Exited bootstrap has no complete response; controller may have started", incomplete["reason"])
        diagnostic = supervisor.load("status_diagnosis").attach(incomplete)["diagnosis"]
        self.assertEqual("inspect-evidence", diagnostic["next_action"])
        self.assertEqual("uncertain", inspected["status"])
        self.assertTrue(inspected["reconciliation_required"])
        (directory / "bootstrap-1-stdout").write_text("tampered")
        damaged = bootstrap.status(self.project, directory, args[6], args[7])
        self.assertEqual("uncertain", damaged["status"])
        self.assertTrue(damaged["reconciliation_required"])
        self.assertIn("output changed", damaged["reason"])

    def test_existing_later_attempt_is_observed_after_an_incomplete_exited_attempt(self):
        args = self.args()
        self.response.write_text("not a valid proposal")
        first = bootstrap.advance(*args)
        directory = Path(first["bootstrap_dir"])
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            observed = bootstrap.journal.inspect(directory, "bootstrap-1")
            if observed.get("status") == "finished":
                break
            time.sleep(.05)
        self.assertEqual("finished", observed["status"], observed)
        config = json.loads((directory / "bootstrap-config.json").read_text())
        intent = observed["intent"]
        later = bootstrap.journal.execute(directory, "bootstrap-2", intent["argv"], self.project,
                    json.dumps(config, sort_keys=True, ensure_ascii=True), intent["locks"], deadline=intent.get("deadline"))
        self.assertEqual("finished", later["status"], later)
        self.assertEqual(0, later["result"]["exit_code"])
        (directory / "bootstrap-1-result.json").unlink()
        stdout = directory / "bootstrap-1-stdout"
        stdout.write_text('{"status":')
        end_path = directory / "bootstrap-1-process-end.json"
        end = json.loads(end_path.read_text())
        end["stdout_sha256"] = hashlib.sha256(stdout.read_bytes()).hexdigest()
        end_path.write_text(json.dumps(end))
        with (directory / "bootstrap-2.lock").open("r+") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.assertEqual("running", bootstrap.status(self.project, directory, args[6], args[7])["status"])
            self.assertEqual("running", bootstrap.advance(*args)["status"])
        with patch.object(bootstrap.journal, "start_worker", side_effect=AssertionError("unexpected retry")):
            status = bootstrap.status(self.project, directory, args[6], args[7])
            resumed = bootstrap.advance(*args)
        self.assertEqual(status, {**resumed, "bootstrap_deadline_at": status["bootstrap_deadline_at"]})
        self.assertEqual("uncertain", status["status"])
        self.assertNotEqual("Exited bootstrap has no complete response", status.get("reason"))
        self.assertFalse((directory / "bootstrap-3-intent.json").exists())


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([BootstrapPreintentRetryTests("test_auto_status_checks_host_selected_target_before_contract_read"),
                               BootstrapPreintentRetryTests("test_auto_status_requires_both_host_selected_target_fields"),
                               BootstrapPreintentRetryTests("test_auto_status_diagnoses_matching_host_selected_target"),
                               BootstrapPreintentRetryTests("test_auto_status_config_hash_requires_host_selected_target"),
                               BootstrapPreintentRetryTests("test_controller_observation_forwards_independently_retained_config_hash"),
                               BootstrapPreintentRetryTests("test_controller_observation_exposes_the_verified_start_config_hash"),
                               BootstrapPreintentRetryTests("test_completed_bootstrap_controller_keeps_a_live_operation_uncertain"),
                               BootstrapPreintentRetryTests("test_controller_completion_observation_retains_recorded_operation"),
                               BootstrapPreintentRetryTests("test_controller_observation_must_not_import_excluded_supervisor"),
                               BootstrapPreintentRetryTests("test_controller_observation_must_not_import_inherited_excluded_supervisor"),
                               BootstrapPreintentRetryTests("test_helper_import_guard_rejects_symlink_to_excluded_target"),
                               BootstrapPreintentRetryTests("test_helper_import_guard_rejects_permitted_symlink_and_scan_failure"),
                               BootstrapPreintentRetryTests("test_auto_status_must_guard_bootstrap_import_against_caller_exclusion"),
                               BootstrapPreintentRetryTests("test_auto_status_must_guard_bootstrap_import_against_inherited_exclusion"),
                               BootstrapPreintentRetryTests("test_auto_status_rejects_malformed_repository_mapping_before_import"),
                               BootstrapPreintentRetryTests("test_auto_status_rejects_exclusion_with_symlinked_parent_before_import"),
                               BootstrapPreintentRetryTests("test_initial_import_guard_refuses_aliases_and_symlinked_helpers"),
                               BootstrapPreintentRetryTests("test_auto_status_never_rebinds_after_observation_or_diagnosis_failure"),
                               BootstrapPreintentRetryTests("test_auto_status_guards_diagnosis_import_before_loading_it"),
                               BootstrapPreintentRetryTests("test_auto_status_fallback_retains_multiple_active_attempts"),
                               BootstrapPreintentRetryTests("test_import_failures_require_reconciliation"),
                               BootstrapPreintentRetryTests("test_legacy_contract_change_during_observation_requires_reconciliation"),
                               BootstrapPreintentRetryTests("test_receipt_honors_adopted_contract_policy_before_observing_controller"),
                               BootstrapPreintentRetryTests("test_blocked_response_after_receipt_does_not_recommend_start"),
                               BootstrapPreintentRetryTests("test_receipt_response_with_contract_preserves_startup_failure"),
                               BootstrapPreintentRetryTests("test_selected_target_requires_receipt_before_opening_contract"),
                               BootstrapPreintentRetryTests("test_bootstrap_status_checks_caller_target_before_controller_observation"),
                               BootstrapPreintentRetryTests("test_receipt_alone_does_not_authorize_an_unobserved_start"),
                               BootstrapPreintentRetryTests("test_receipt_contract_change_during_status_requires_reconciliation"),
                               BootstrapPreintentRetryTests("test_conflicting_completed_response_exposes_observed_controller_stage"),
                               BootstrapPreintentRetryTests("test_conflicting_completed_response_observes_busy_control_lock"),
                               BootstrapPreintentRetryTests("test_receipt_contract_change_during_running_controller_observation_is_rejected"),
                               BootstrapPreintentRetryTests("test_controller_observation_error_is_not_hidden_by_later_completed_observation"),
                               BootstrapPreintentRetryTests("test_missing_output_after_inspection_requires_reconciliation"),
                               BootstrapPreintentRetryTests("test_invalid_deadline_keeps_live_operation_observable"),
                               BootstrapPreintentRetryTests("test_invalid_deadline_observes_real_held_bootstrap_lock"),
                               BootstrapPreintentRetryTests("test_invalid_binding_rejoins_controller_only_from_bound_response"),
                               BootstrapPreintentRetryTests("test_invalid_binding_audits_real_retry_artifacts"),
                               BootstrapPreintentRetryTests("test_incomplete_or_inconsistent_bootstrap_binding_cannot_suggest_retry"),
                               BootstrapPreintentRetryTests("test_legacy_bootstrap_without_deadline_requires_matching_launch"),
                               BootstrapPreintentRetryTests("test_bootstrap_status_preserves_response_and_config_deadlines"),
                               BootstrapPreintentRetryTests("test_expired_finished_bootstrap_does_not_suggest_repeat"),
                               BootstrapPreintentRetryTests("test_preintent_failure_retires_once_and_retries_without_resetting_identity"),
                               BootstrapPreintentRetryTests("test_preintent_failures_consume_bounded_attempts"),
                               BootstrapPreintentRetryTests("test_missing_launch_evidence_is_not_assumed_safe_to_retry"),
                               BootstrapPreintentRetryTests("test_worker_launch_without_terminal_evidence_is_not_repeated"),
                               BootstrapPreintentRetryTests("test_rejoining_running_worker_uses_its_recorded_interpreter"),
                               BootstrapPreintentRetryTests("test_failed_bootstrap_is_not_retried_when_controller_may_have_started"),
                               BootstrapPreintentRetryTests("test_receipt_write_failure_stops_before_controller_control"),
                               BootstrapPreintentRetryTests("test_receipt_rejects_adoption_that_loses_request_read_exclusions"),
                               BootstrapPreintentRetryTests("test_retained_policy_accepts_broader_exclusion_and_root_alias"),
                               BootstrapPreintentRetryTests("test_legacy_bootstrap_hands_off_policy_without_emitting_receipt"),
                               BootstrapPreintentRetryTests("test_failed_bootstrap_history_observes_all_later_live_attempts"),
                               BootstrapPreintentRetryTests("test_exited_attempt_remains_visible_past_retirements_and_corruption"),
                               BootstrapPreintentRetryTests("test_second_attempt_runs_real_bootstrap_worker"),
                               BootstrapPreintentRetryTests("test_completed_bootstrap_response_is_recovered_after_worker_result_loss"),
                               BootstrapPreintentRetryTests("test_existing_later_attempt_is_observed_after_an_incomplete_exited_attempt")])
