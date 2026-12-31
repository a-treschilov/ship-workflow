"""Contract loading honors inherited exclusions before opening its bytes."""

from contextlib import contextmanager
import builtins
import fcntl
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from lifecycle_context import workflow
from lifecycle_fixtures import LifecycleFixture
from autonomous_schedule_fixtures import supervisor


class ContractInheritedPolicyTests(LifecycleFixture, unittest.TestCase):
    def test_restricted_pending_failed_check_never_loads_unsupported_verifier(self):
        value = {"slice_schedules": {"api": {}}, "_read_policy": (("/private", ("file",)),)}
        reservation = {"path": "/run/auth.json", "sha256": "sha"}
        rows = [(1, Path("/run/api/state-1.json"), {"status": "implemented", "slice_failed_check_reservation": reservation})]
        with patch.object(workflow, "contract", return_value=value), patch.object(workflow, "history", return_value=rows), \
             patch.object(workflow, "_load_internal", side_effect=AssertionError("restricted verifier was loaded")) as load:
            with self.assertRaisesRegex(ValueError, "read exclusions"):
                workflow.pending_slice_failed_check("/run/contract.json", "api")
            rows[-1][2]["slice_failed_check_recovery_path"] = "/run/recovery.json"
            with self.assertRaisesRegex(ValueError, "read exclusions"):
                workflow.pending_slice_failed_check("/run/contract.json", "api")
            rows[-1][2]["status"] = "blocked"
            self.assertIsNone(workflow.pending_slice_failed_check("/run/contract.json", "api"))
            load.assert_not_called()

    def test_check_runner_enforces_inherited_policy_and_selected_contract_in_child(self):
        path = Path(self.contract).resolve()
        runner = Path(__file__).resolve().parents[1] / "ship_run_checks.py"
        expected = workflow.sha(path)
        command = [sys.executable, "-I", "-B", str(runner), "checks", "--contract", str(path),
                   "--repo", "api", "--scope", str(self.scope), "--out-dir", str(self.run / "checks"),
                   "--group", "preflight_checks"]
        def invoke(policy):
            binding = {"contract_path": str(path), "contract_sha256": expected, "inherited_policy": policy}
            with tempfile.TemporaryFile() as handoff:
                handoff.write(json.dumps(binding).encode())
                handoff.seek(0)
                env = {**os.environ, "SHIP_CONTROLLER_BINDING_FD": str(handoff.fileno())}
                return subprocess.run(command, env=env, pass_fds=(handoff.fileno(),), capture_output=True, text=True)
        denied = invoke([(str(path.parent), [path.name])])
        self.assertNotEqual(0, denied.returncode)
        self.assertIn("read_excludes", denied.stderr)
        path.write_bytes(path.read_bytes() + b" ")
        changed = invoke([])
        self.assertNotEqual(0, changed.returncode)
        self.assertIn("contract changed", changed.stderr.lower())
        self.assertFalse((self.run / "checks").exists())

    def test_allowed_contract_is_loaded_with_inherited_policy(self):
        policy = ((str(self.run), ("private.json",)),)
        value = workflow.contract(self.contract, inherited_policy=policy)
        self.assertEqual(self.c["run_id"], value["run_id"])
        self.assertEqual(policy, workflow.read_policy(value))

    def test_excluded_contract_is_not_opened(self):
        path = Path(self.contract).resolve()
        policy = ((str(path.parent), (path.name,)),)
        with patch.object(workflow.state, "capture_open", wraps=workflow.state.capture_open) as opened:
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                workflow.contract(path, inherited_policy=policy)
            opened.assert_not_called()

    def test_replacing_contract_with_excluded_symlink_cannot_redirect_open(self):
        path = Path(self.contract).resolve()
        secret = self.run.resolve() / "private.json"
        secret.write_text('{"secret": "must not be read"}')
        policy = ((str(self.run.resolve()), (secret.name,)),)
        original_open = workflow.state.capture_open
        replaced = []

        @contextmanager
        def substitute(candidate, *args, **kwargs):
            if Path(candidate) == path and not replaced:
                path.unlink()
                path.symlink_to(secret)
                replaced.append(True)
            with original_open(candidate, *args, **kwargs) as handle:
                yield handle

        with patch.object(workflow.state, "capture_open", side_effect=substitute):
            with self.assertRaisesRegex(ValueError, "Missing absolute file"):
                workflow.contract(path, inherited_policy=policy)
        self.assertEqual([True], replaced)

    def test_selected_contract_hash_is_checked_on_the_bytes_used_for_validation(self):
        path = Path(self.contract).resolve()
        expected = workflow.sha(path)
        policy = ((str(self.repo), ("private",)),)
        original_open = workflow.state.capture_open

        @contextmanager
        def substitute(candidate, *args, **kwargs):
            path.write_text('{"repo_paths": {}, "read_excludes": {}}')
            with original_open(candidate, *args, **kwargs) as handle:
                yield handle

        with patch.object(workflow.state, "capture_open", side_effect=substitute):
            with patch.object(workflow.contract_rules, "validate_contract_header") as validation:
                with self.assertRaisesRegex(ValueError, "Contract changed before validation"):
                    workflow.contract(path, inherited_policy=policy, expected_sha256=expected)
                validation.assert_not_called()

    def test_direct_scheduler_rejects_contract_swap_before_validation(self):
        path = Path(self.contract).resolve()
        schedule = supervisor.schedule
        original_contract = schedule.workflow.contract
        def replace_before_validation(contract, **kwargs):
            path.write_bytes(path.read_bytes() + b" ")
            return original_contract(contract, **kwargs)
        with patch.object(schedule.workflow, "contract", side_effect=replace_before_validation), \
             patch.object(schedule, "_bound_step") as step:
            with self.assertRaisesRegex(ValueError, "Contract changed before validation"):
                schedule.step(str(self.root.resolve()), str(path), "codex", sys.executable)
            step.assert_not_called()

    def test_direct_scheduler_respects_enclosing_contract_exclusion(self):
        path = Path(self.contract).resolve()
        policy = ((str(path.parent), (path.name,)),)
        digest = workflow.sha(path)
        with workflow.state.controller_binding.scope(path, policy, digest), \
             patch.object(workflow.state, "capture_open", side_effect=AssertionError("excluded contract opened")):
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                supervisor.schedule.step(str(self.root.resolve()), str(path), "codex", sys.executable)

    def test_runtime_guard_uses_selected_contract_bytes_before_checking_paths(self):
        path = Path(self.contract).resolve()
        expected = workflow.sha(path)
        policy = ((str(self.run), ("private.json",)),)
        private = self.run / "private.json"
        private.write_text("secret")
        with self.assertRaisesRegex(ValueError, "read_excludes"):
            supervisor.runtime.guard(path, [private], inherited_policy=policy, expected_sha256=expected)
        path.write_text('{"repo_paths": {}, "read_excludes": {}}')
        with self.assertRaisesRegex(ValueError, "Runtime contract changed"):
            supervisor.runtime.guard(path, [private], inherited_policy=policy, expected_sha256=expected)

    def test_hash_bound_validation_accepts_contract_alias_without_exclusions(self):
        path = Path(self.contract)
        alias = path.with_name("contract-alias.json")
        alias.symlink_to(path)
        value = workflow.contract(alias, expected_sha256=workflow.sha(path))
        self.assertEqual(self.c["run_id"], value["run_id"])

    def test_digest_rejects_replaced_contract_before_reading_excluded_path(self):
        path = Path(self.contract)
        expected = workflow.sha(path)
        private = self.repo / "private"
        private.mkdir()
        secret = private / "secret"
        secret.write_text("secret")
        changed = {**self.c, "repo_paths": {"api": str(secret)}}
        path.write_text(json.dumps(changed))
        result = workflow.digest(path, "api", inherited_policy=((str(self.repo), ("private",)),),
                                 expected_sha256=expected)
        self.assertEqual("failed", result["status"])
        self.assertIn("Contract changed before digest", result["errors"]["contract"])

    def test_history_audit_rejects_replaced_contract_before_loading_history(self):
        path = Path(self.contract)
        expected = workflow.sha(path)
        path.write_text(json.dumps({**self.c, "run_id": "replacement"}))
        with patch.object(workflow.state, "capture_open", wraps=workflow.state.capture_open) as captured:
            with self.assertRaisesRegex(ValueError, "Historical contract changed before audit"):
                workflow.validate_history(path, "api", inherited_policy=((str(self.repo), ("private",)),),
                                          expected_sha256=expected)
        self.assertNotIn(self.run / "api" / "state-1.json", [call.args[0] for call in captured.call_args_list])

    def test_slice_history_audit_rechecks_contract_even_with_shared_cache(self):
        path = Path(self.contract)
        expected = workflow.sha(path)
        path.write_text(json.dumps({**self.c, "run_id": "replacement"}))
        with self.assertRaisesRegex(ValueError, "Historical slice contract changed before audit"):
            workflow.audit_slice_history(path, "api", "slice-a", inherited_policy=((str(self.repo), ("private",)),),
                                         expected_sha256=expected, cache={})

    def test_slice_history_rejects_contract_swap_between_parse_and_seal(self):
        path = Path(self.contract)
        expected = workflow.sha(path)
        original_sha = workflow.guarded_sha
        def substitute(candidate, value):
            if Path(candidate) == path:
                path.write_text(json.dumps({**self.c, "run_id": "replacement"}))
            return original_sha(candidate, value)
        with patch.object(workflow, "guarded_sha", side_effect=substitute):
            with self.assertRaisesRegex(ValueError, "Historical slice contract changed during audit"):
                workflow.audit_slice_history(path, "api", "slice-a", expected_sha256=expected, cache={})

    def test_json_policy_handoff_is_normalized_and_rejects_invalid_paths(self):
        self.assertEqual(((str(self.repo), ("private",)),),
                         supervisor.runtime.normalize_policy([[str(self.repo), ["private"]]]))
        with self.assertRaises(ValueError):
            supervisor.runtime.normalize_policy([[str(self.repo), ["../outside"]]])

    def test_archive_review_inputs_reject_changed_contract_before_certificate(self):
        path = Path(self.contract)
        expected = workflow.sha(path)
        path.write_text(json.dumps({**self.c, "run_id": "replacement"}))
        with patch.object(supervisor.schedule.archive_review.workflow.state, "capture_open", wraps=workflow.state.capture_open) as opened:
            with self.assertRaisesRegex(ValueError, "Contract changed before validation"):
                supervisor.schedule.archive_review.inputs(path, lambda *_: {},
                    inherited_policy=((str(self.repo), ("private",)),), expected_contract_sha256=expected)
        self.assertNotIn(self.run / "completion.json", [call.args[0] for call in opened.call_args_list])

    def test_bound_inventory_journal_refuses_publication_after_contract_swap(self):
        path = Path(self.contract)
        expected = workflow.sha(path)
        output = self.run / "inventory.json"
        policy = ((str(self.repo), ("private",)),)
        bound = supervisor.runtime.BoundJournal(supervisor.journal, path, policy, expected)
        path.write_text(json.dumps({**self.c, "run_id": "replacement"}))
        with self.assertRaisesRegex(ValueError, "Runtime contract changed"):
            bound.publish(output, {"inventory": []}, policy_contract=str(path))
        self.assertFalse(output.exists())

    def test_journal_implicitly_uses_active_controller_binding(self):
        path = Path(self.contract).resolve()
        expected = workflow.sha(path)
        output = self.run.resolve() / "review-output.json"
        policy = ((str(self.repo.resolve()), ("private",)),)
        with workflow.state.controller_binding.scope(path, policy, expected):
            path.write_bytes(path.read_bytes() + b" ")
            with self.assertRaisesRegex(ValueError, "Runtime contract changed"):
                supervisor.journal.publish(output, {"status": "reviewed"})
        self.assertFalse(output.exists())

    def test_bound_helper_refuses_publication_after_contract_swap(self):
        path = Path(self.contract).absolute()
        output = self.run / "helper-output.json"
        binding = {"contract_path": str(path), "contract_sha256": workflow.sha(path),
                   "inherited_policy": [[str(self.repo), ["private"]]]}
        with patch.object(workflow.state, "_helper_access_binding", None):
            workflow.state.configure_helper_binding(binding)
            path.write_bytes(path.read_bytes() + b" ")
            with self.assertRaisesRegex(ValueError, "Helper contract changed"):
                workflow.state.write_once(output, {"status": "initialized"}, pinned=True)
        self.assertFalse(output.exists())

    def test_helper_rechecks_contract_after_temporary_write_before_link(self):
        path = Path(self.contract).resolve()
        output = self.run.resolve() / "helper-output.json"
        binding = {"contract_path": str(path), "contract_sha256": workflow.sha(path),
                   "inherited_policy": [[str(self.repo), ["private"]]]}
        def write_and_replace(handle):
            handle.write(b"{}")
            path.write_bytes(path.read_bytes() + b" ")
        with patch.object(workflow.state, "_helper_access_binding", None):
            workflow.state.configure_helper_binding(binding)
            with self.assertRaisesRegex(ValueError, "Helper contract changed"):
                workflow.state.publish_once(output, write_and_replace, pinned=True)
        self.assertFalse(output.exists())

    def test_bound_journal_rechecks_contract_after_temporary_write_before_link(self):
        path = Path(self.contract).resolve()
        expected = workflow.sha(path)
        output = self.run.resolve() / "journal-output.json"
        policy = ((str(self.repo), ("private",)),)
        bound = supervisor.runtime.BoundJournal(supervisor.journal, path, policy, expected)
        original_fsync = supervisor.journal.os.fsync
        def replace_before_commit(fd):
            original_fsync(fd)
            path.write_bytes(path.read_bytes() + b" ")
        with patch.object(supervisor.journal.os, "fsync", side_effect=replace_before_commit):
            with self.assertRaisesRegex(ValueError, "Runtime contract changed"):
                bound.publish(output, {"status": "initialized"}, policy_contract=str(path))
        self.assertFalse(output.exists())

    def test_helper_binding_applies_to_nested_history_and_rejects_conflicting_hash(self):
        path = Path(self.contract).absolute()
        binding = {"contract_path": str(path), "contract_sha256": workflow.sha(path),
                   "inherited_policy": [[str(self.repo), ["private"]]]}
        with patch.object(workflow.state, "_helper_access_binding", None), \
             patch.object(workflow, "_helper_access_binding", None):
            workflow.configure_helper_binding(binding)
            policies, expected = workflow.helper_contract_binding(path, (), None)
            self.assertEqual(((str(self.repo), ("private",)),), policies)
            self.assertEqual(binding["contract_sha256"], expected)
            with self.assertRaisesRegex(ValueError, "Conflicting helper contract hash"):
                workflow.helper_contract_binding(path, (), "0" * 64)
            with patch.object(workflow.history_audit, "validate_history", return_value={}) as audit:
                workflow.validate_history(path, "api")
            self.assertEqual(policies, audit.call_args.kwargs["inherited_policy"])
            self.assertEqual(expected, audit.call_args.kwargs["expected_sha256"])

    def test_helper_applies_inherited_policy_before_reading_related_contract(self):
        path = Path(self.contract).resolve()
        private = self.repo.resolve() / "private.json"
        private.write_text('{"secret": "do not read"}')
        binding = {"contract_path": str(path), "contract_sha256": workflow.sha(path),
                   "inherited_policy": [[str(self.repo.resolve()), ["private.json"]]]}
        with patch.object(workflow.state, "_helper_access_binding", None):
            workflow.state.configure_helper_binding(binding)
            with patch.object(workflow.state, "capture_open", wraps=workflow.state.capture_open) as opened:
                with self.assertRaisesRegex(ValueError, "read_excludes"):
                    workflow.state.contract_read_policy(private)
                opened.assert_not_called()

    def test_reservation_historical_replay_keeps_nested_binding(self):
        path = Path(self.contract).absolute()
        expected = workflow.sha(path)
        policies = ((str(self.repo), ("private",)),)
        def pending(contract, repo, *, workflow):
            return workflow.validate_history_historical(contract, repo, [])
        with patch.object(workflow, "contract", return_value={"slice_schedules": {"api": {}}}), \
             patch.object(workflow.slice_repo_repair_reservation_module, "pending", side_effect=pending), \
             patch.object(workflow.history_audit, "validate_history", return_value={}) as audit:
            workflow.pending_slice_repo_recovery(path, "api", inherited_policy=policies, expected_sha256=expected)
        self.assertEqual(policies, audit.call_args.kwargs["inherited_policy"])
        self.assertEqual(expected, audit.call_args.kwargs["expected_sha256"])
        self.assertIsNone(workflow._nested_access_binding.get())

    def test_controller_binding_reaches_separately_loaded_stage_modules(self):
        path = Path(self.contract).resolve()
        expected = workflow.sha(path)
        policy = ((str(self.repo.resolve()), ("private",)),)
        schedule = supervisor.schedule
        stage = schedule.implementation
        self.assertIs(workflow.state.controller_binding, stage.runtime.state.controller_binding)
        with workflow.state.controller_binding.scope(path, policy, expected):
            value = stage.workflow.contract(path)
            self.assertIn(policy[0], stage.workflow.read_policy(value))
            path.write_bytes(path.read_bytes() + b" ")
            with self.assertRaisesRegex(ValueError, "Contract changed before validation"):
                stage.workflow.contract(path)
            with self.assertRaisesRegex(ValueError, "Runtime contract changed"):
                stage.runtime.guard(path, [])
        self.assertIsNone(workflow.state.controller_binding.current())

    def test_temporary_read_restrictions_preserve_original_worker_selection(self):
        path = Path(self.contract).resolve()
        inherited = ((str(self.repo.resolve()), ("private",)),) * 2
        extra = ((str(self.repo.resolve()), ("additional",)),)
        binding = workflow.state.controller_binding
        with binding.scope(path, inherited, "a" * 64):
            selected = dict(binding.current())
            with binding.read_scope(path, extra):
                self.assertEqual(selected, binding.current())
                self.assertEqual((*inherited, *extra), binding.merge(path)[0])
                with binding.scope(path, (), None):
                    self.assertEqual(selected, binding.current())
                    self.assertEqual((*inherited, *extra), binding.merge(path)[0])
            self.assertEqual(inherited, binding.merge(path)[0])
        with binding.read_scope(path, extra):
            self.assertIsNone(binding.current())
            self.assertEqual(extra, binding.merge(path)[0])
            self.assertEqual(extra, binding.merge(path.parent / "other.json")[0])

    def test_controller_binding_cannot_be_weakened_by_nested_scope(self):
        path = Path(self.contract).resolve()
        policy = ((str(self.repo.resolve()), ("private",)),)
        binding = workflow.state.controller_binding
        with binding.scope(path, policy, "a" * 64):
            with binding.scope(path, (), None):
                self.assertEqual((policy, "a" * 64), binding.merge(path))
            with self.assertRaisesRegex(ValueError, "Conflicting controller contract hash"):
                with binding.scope(path, (), "b" * 64):
                    pass
        self.assertIsNone(binding.current())

    def test_nested_binding_preserves_original_policy_sequence(self):
        path = Path(self.contract).resolve()
        restriction = (str(self.repo.resolve()), ("private",))
        policy = (restriction, restriction)
        binding = workflow.state.controller_binding
        with binding.scope(path, policy, "a" * 64):
            with binding.scope(path, policy, "a" * 64):
                self.assertEqual(policy, binding.current()["inherited_policy"])

    def test_helper_main_shares_binding_with_independently_loaded_runtime(self):
        path = Path(self.contract).resolve()
        policy = ((str(self.repo.resolve()), ("private",)),)
        binding = {"contract_path": str(path), "contract_sha256": workflow.sha(path), "inherited_policy": policy}
        observed = []
        def dispatch(args):
            observed.append(supervisor.runtime.state.controller_binding.current())
        with patch.object(workflow.state, "_helper_access_binding", None), \
             patch.object(sys, "argv", ["ship_state.py", "validate-run", "--contract", str(path),
                                        "--attempt-id", "bound", "--access-binding-stdin"]), \
             patch.object(sys, "stdin", io.StringIO(json.dumps(binding))), \
             patch.object(workflow.state, "main_dispatch", side_effect=dispatch):
            workflow.state.main()
        self.assertEqual([binding], observed)
        self.assertIsNone(supervisor.runtime.state.controller_binding.current())

    def test_evidence_batch_keeps_its_stdin(self):
        path = Path(__file__).resolve().parents[2] / "lib/state_cli.py"
        spec = importlib.util.spec_from_file_location("ship_test_state_cli_binding", path)
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        parser = cli.build_parser("test", workflow.state.END_REASONS)
        args = parser.parse_args(["record-evidence", "--contract", self.contract, "--batch", "-"])
        self.assertEqual("-", args.batch)
        self.assertFalse(args.access_binding_stdin)
        args = parser.parse_args(["validate-submission", "--contract", self.contract, "--repo", "api",
                                  "--matrix", "/matrix", "--manifest", "/manifest", "--access-binding-stdin"])
        self.assertTrue(args.access_binding_stdin)
        script = Path(__file__).resolve().parents[1] / "ship_state.py"
        result = subprocess.run([sys.executable, "-I", "-B", str(script), "record-evidence", "--contract",
                                 self.contract, "--batch", "-", "--access-binding-stdin"],
                                input="[]", capture_output=True, text=True)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("Evidence batch stdin cannot share", result.stderr)

    def test_detached_worker_rejects_contract_swap_before_worker_reads(self):
        path = Path(self.contract).resolve()
        expected = workflow.sha(path)
        policy = ((str(self.repo.resolve()), ("private",)),)
        directory = self.run.resolve() / "operations"
        directory.mkdir()
        marker = self.root.resolve() / "worker-ran"
        journal = supervisor.journal
        popen = subprocess.Popen
        def replace_before_payload(*args, **kwargs):
            process = popen(*args, **kwargs)
            path.write_bytes(path.read_bytes() + b" ")
            return process
        with workflow.state.controller_binding.scope(path, policy, expected), \
             patch.object(journal.subprocess, "Popen", side_effect=replace_before_payload):
            worker = journal.start_worker(directory, "bound-test", [sys.executable, "-c",
                "from pathlib import Path; Path(%r).touch()" % str(marker)], self.repo.resolve(),
                policy_contract=str(path))
            self.assertNotEqual(0, worker.wait(timeout=20))
        self.assertFalse(marker.exists())
        self.assertFalse((directory / "bound-test-intent.json").exists())
        self.assertIn("Runtime contract changed", (directory / "bound-test-worker-stderr").read_text())

    def test_running_worker_cannot_be_joined_under_different_policy(self):
        path = Path(self.contract).resolve()
        expected = workflow.sha(path)
        directory = self.run.resolve() / "operations"
        directory.mkdir()
        journal = supervisor.journal
        command = [sys.executable, "-c", "pass"]
        popen = subprocess.Popen
        def held_worker(argv, **kwargs):
            return popen([sys.executable, "-c", "import sys,time; sys.stdin.buffer.read(); time.sleep(30)"], **kwargs)
        with patch.object(journal.subprocess, "Popen", side_effect=held_worker):
            with workflow.state.controller_binding.scope(path, (), expected):
                worker = journal.start_worker(directory, "bound-test", command, self.repo.resolve(),
                                              policy_contract=str(path))
            try:
                self.assertEqual("running", journal.inspect(directory, "bound-test")["status"])
                policy = ((str(self.repo.resolve()), ("private",)),)
                with workflow.state.controller_binding.scope(path, policy, expected):
                    status = journal.inspect_current(directory, "bound-test")
                    self.assertEqual(("running", "unverified"), (status["status"], status["binding_status"]))
                    with self.assertRaisesRegex(ValueError, "worker controller binding differs"):
                        journal.start_worker(directory, "bound-test", command, self.repo.resolve(),
                                             policy_contract=str(path))
                self.assertEqual("running", journal.inspect(directory, "bound-test")["status"])
            finally:
                worker.terminate()
                worker.wait(timeout=10)

    def test_new_bound_preflight_seals_original_lock_in_request_and_intent(self):
        path = Path(self.contract).resolve()
        expected = workflow.sha(path)
        directory = self.run.resolve() / "operations"
        directory.mkdir()
        identifier = "auto-preflight-lock-binding"
        journal = supervisor.journal
        command = [sys.executable, "-c", "print('checked')"]
        with workflow.state.controller_binding.scope(path, (), expected):
            worker = journal.start_worker(directory, identifier, command, self.repo.resolve(),
                                          policy_contract=str(path))
            self.assertEqual(0, worker.wait(timeout=20))
            launch, _ = journal.read(directory / (identifier + "-worker-request.json"))
            intent, _ = journal.read(directory / (identifier + "-intent.json"))
            identity, digest = journal.read(directory / (identifier + "-worker-lock.json"))
            self.assertEqual(digest, launch["worker_lock_sha256"])
            self.assertEqual(digest, intent["worker_lock_sha256"])
            self.assertEqual(expected, identity["contract_sha256"])
            self.assertEqual("finished", journal.inspect_current(directory, identifier)["status"])
            lock = directory / (identifier + ".lock")
            lock.unlink()
            lock.touch(mode=0o600)
            observed = journal.inspect_current(directory, identifier)
            self.assertEqual(("uncertain", "unverified"), (observed["status"], observed["binding_status"]))
            with self.assertRaisesRegex(ValueError, "lock identity changed"):
                journal.execute(directory, identifier, command, self.repo.resolve(), policy_contract=str(path))
            lock.unlink()
            with self.assertRaisesRegex(ValueError, "reconciliation"):
                journal.execute(directory, identifier, command, self.repo.resolve(), policy_contract=str(path))
            self.assertFalse(lock.exists())

    def test_new_bound_preflight_incomplete_lock_identity_is_not_relaunched(self):
        path = Path(self.contract).resolve()
        expected = workflow.sha(path)
        directory = self.run.resolve() / "operations"
        directory.mkdir()
        identifier = "auto-preflight-interrupted-binding"
        journal = supervisor.journal
        lock = directory / (identifier + ".lock")
        lock.touch(mode=0o600)
        os.link(lock, directory / (identifier + "-worker-lock"))
        with workflow.state.controller_binding.scope(path, (), expected), \
             patch.object(journal.subprocess, "Popen") as popen:
            with self.assertRaisesRegex(ValueError, "reconciliation"):
                journal.start_worker(directory, identifier, [sys.executable, "-c", "pass"],
                                     self.repo.resolve(), policy_contract=str(path))
            popen.assert_not_called()
        self.assertFalse((directory / (identifier + "-worker-request.json")).exists())

    def test_new_bound_preflight_does_not_load_excluded_worker_imports(self):
        path = Path(self.contract).resolve()
        expected = workflow.sha(path)
        directory = self.run.resolve() / "operations"
        directory.mkdir()
        journal = supervisor.journal
        library = Path(journal.__file__).resolve().parent
        policy = ((str(library), ("runtime_access.py",)),)
        original_spec = importlib.util.spec_from_file_location
        def guarded_spec(name, location, *args, **kwargs):
            self.assertNotEqual(library / "runtime_access.py", Path(location), "excluded helper was loaded")
            return original_spec(name, location, *args, **kwargs)
        with workflow.state.controller_binding.scope(path, policy, expected), \
             patch.object(importlib.util, "spec_from_file_location", side_effect=guarded_spec), \
             patch.object(journal.subprocess, "Popen") as popen:
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                journal.start_worker(directory, "auto-preflight-excluded-import", [sys.executable, "-c", "pass"],
                                     self.repo.resolve(), policy_contract=str(path))
            popen.assert_not_called()
        self.assertEqual([], list(directory.iterdir()))

    def test_new_bound_preflight_unconfirmed_launch_requires_reconciliation(self):
        path = Path(self.contract).resolve()
        expected = workflow.sha(path)
        directory = self.run.resolve() / "operations"
        directory.mkdir()
        identifier = "auto-preflight-unconfirmed-launch"
        journal = supervisor.journal
        command = [sys.executable, "-c", "pass"]
        with workflow.state.controller_binding.scope(path, (), expected):
            with patch.object(journal.subprocess, "Popen", side_effect=OSError("launch outcome unavailable")):
                with self.assertRaisesRegex(OSError, "launch outcome unavailable"):
                    journal.start_worker(directory, identifier, command, self.repo.resolve(), policy_contract=str(path))
            launch_path = directory / (identifier + "-worker-request.json")
            original = launch_path.read_bytes()
            observed = journal.inspect_current(directory, identifier)
            self.assertEqual(("uncertain", "unverified"), (observed["status"], observed["binding_status"]))
            self.assertIn("requires reconciliation", observed["binding_reason"])
            with patch.object(journal.subprocess, "Popen") as popen:
                with self.assertRaisesRegex(ValueError, "requires reconciliation"):
                    journal.start_worker(directory, identifier, command, self.repo.resolve(), policy_contract=str(path))
                popen.assert_not_called()
            self.assertEqual(original, launch_path.read_bytes())
            self.assertFalse((directory / (identifier + "-intent.json")).exists())
        unbound = journal.inspect_current(directory, identifier)
        self.assertEqual(("uncertain", "unverified"), (unbound["status"], unbound["binding_status"]))

    def test_new_bound_preflight_does_not_publish_result_after_lock_replacement(self):
        path = Path(self.contract).resolve()
        expected = workflow.sha(path)
        directory = self.run.resolve() / "operations"
        directory.mkdir()
        identifier = "auto-preflight-replaced-while-running"
        command = [sys.executable, "-c", "pass"]
        journal = supervisor.journal
        with workflow.state.controller_binding.scope(path, (), expected):
            with patch.object(journal.subprocess, "Popen", side_effect=OSError("dispatch interrupted")):
                with self.assertRaisesRegex(OSError, "dispatch interrupted"):
                    journal.start_worker(directory, identifier, command, self.repo.resolve(), policy_contract=str(path))
            launch, _ = journal.read(directory / (identifier + "-worker-request.json"))
            lock = directory / (identifier + ".lock")
            descriptor = os.open(lock, os.O_RDWR | os.O_NOFOLLOW)
            def replace_during_execution(*_args, **_kwargs):
                lock = directory / (identifier + ".lock")
                lock.unlink()
                lock.touch(mode=0o600)
                return {"exit_code": 0, "error": None}
            with patch.object(journal, "run_process", side_effect=replace_during_execution):
                with self.assertRaisesRegex(ValueError, "lock identity changed"):
                    journal.execute(directory, identifier, command, self.repo.resolve(), policy_contract=str(path),
                                    inherited_lock=descriptor, worker_lock_sha256=launch["worker_lock_sha256"])
            self.assertTrue((directory / (identifier + "-intent.json")).exists())
            self.assertFalse((directory / (identifier + "-result.json")).exists())
            observed = journal.inspect_current(directory, identifier)
            self.assertEqual(("uncertain", "unverified"), (observed["status"], observed["binding_status"]))

    def test_historical_result_without_worker_binding_remains_observable_but_unverified(self):
        path = Path(self.contract).resolve()
        expected = workflow.sha(path)
        directory = self.run.resolve() / "operations"
        directory.mkdir()
        journal = supervisor.journal
        result = journal.execute(directory, "historical", [sys.executable, "-c", "print('done')"],
                                 self.repo.resolve())
        self.assertEqual("finished", result["status"])
        with workflow.state.controller_binding.scope(path, (), expected):
            self.assertEqual("finished", journal.inspect(directory, "historical")["status"])
            observed = journal.inspect_current(directory, "historical")
            self.assertEqual(("uncertain", "unverified"), (observed["status"], observed["binding_status"]))
            self.assertIn("requires controller binding reconciliation", observed["binding_reason"])
            self.assertEqual("finished", observed["observation"]["status"])
        self.assertFalse((directory / "historical-worker-binding.json").exists())

    def test_status_reconciles_real_finished_worker_only_with_original_binding(self):
        path = Path(self.contract).resolve()
        expected = workflow.sha(path)
        directory = self.run.resolve() / "operations"
        directory.mkdir()
        journal = supervisor.journal
        diagnosis = supervisor.load("status_diagnosis")
        result = {"status": "interrupted", "last_result": {"status": "running", "stage": "gates",
                  "repo": "api", "phase_id": "bound-test"}}
        budget = {"status": "valid", "used_passes": 0, "limit": 2, "remaining_passes": 2}
        with workflow.state.controller_binding.scope(path, (), expected):
            worker = journal.start_worker(directory, "bound-test", [sys.executable, "-c", "pass"],
                                          self.repo.resolve(), policy_contract=str(path))
            worker.wait(timeout=20)
            self.assertEqual("finished", journal.inspect_current(directory, "bound-test")["status"])
            with patch.object(supervisor.workflow, "review_budget_status", return_value=budget):
                diagnostic = diagnosis.attach_budget(result, str(path), supervisor.workflow, journal, supervisor.runtime)["diagnosis"]
            self.assertEqual("resume", diagnostic["next_action"])
            self.assertEqual("bound-test", diagnostic["settled_operations"][0]["recorded"]["operation"])
            with patch.object(supervisor.workflow, "review_budget_status", return_value=budget):
                completed = diagnosis.attach_budget({**result, "status": "completed"}, str(path), supervisor.workflow,
                                                    journal, supervisor.runtime)
            self.assertEqual(("completed", "none"), (completed["status"], completed["diagnosis"]["next_action"]))
            archive = {"status": "blocked", "stage": "archive", "completion_revalidation": True,
                       "last_result": {**result["last_result"], "status": "completed"}}
            with patch.object(supervisor.workflow, "review_budget_status", return_value=budget):
                diagnosed = diagnosis.attach_budget(archive, str(path), supervisor.workflow, journal, supervisor.runtime)
            self.assertEqual(("blocked", "archive", "inspect-evidence"),
                             (diagnosed["status"], diagnosed["diagnosis"]["stage"], diagnosed["diagnosis"]["next_action"]))
            self.assertEqual("bound-test", diagnosed["diagnosis"]["settled_operations"][0]["recorded"]["operation"])
        with patch.object(supervisor.workflow, "review_budget_status", return_value=budget):
            diagnostic = diagnosis.attach_budget(result, str(path), supervisor.workflow, journal, supervisor.runtime)["diagnosis"]
        self.assertEqual("inspect-evidence", diagnostic["next_action"])
        self.assertIn("binding is unavailable", diagnostic["operation_binding_error"])
        with patch.object(supervisor.workflow, "review_budget_status", return_value=budget):
            completed = diagnosis.attach_budget({**result, "status": "completed"}, str(path), supervisor.workflow,
                                                journal, supervisor.runtime)
        self.assertEqual(("uncertain", "completed", "inspect-evidence"),
                         (completed["status"], completed["recorded_status"], completed["diagnosis"]["next_action"]))
        binding = directory / "bound-test-worker-binding.json"
        binding.write_text('{}')
        with workflow.state.controller_binding.scope(path, (), expected), \
             patch.object(supervisor.workflow, "review_budget_status", return_value=budget):
            diagnostic = diagnosis.attach_budget(result, str(path), supervisor.workflow, journal, supervisor.runtime)["diagnosis"]
        self.assertEqual("inspect-evidence", diagnostic["next_action"])
        self.assertIn("binding could not be verified", diagnostic["operation_binding_error"])

    @unittest.expectedFailure
    def test_status_cli_rejoins_finished_worker_with_original_binding(self):
        path = Path(self.contract).resolve()
        expected = workflow.sha(path)
        directory = self.run.resolve() / "operations"
        directory.mkdir()
        journal = supervisor.journal
        result = {"status": "interrupted", "last_result": {"status": "running", "stage": "gates",
                  "repo": "api", "phase_id": "bound-test"}}
        budget = {"status": "valid", "used_passes": 0, "limit": 2, "remaining_passes": 2}
        with workflow.state.controller_binding.scope(path, (), expected):
            worker = journal.start_worker(directory, "bound-test", [sys.executable, "-c", "pass"],
                                          self.repo.resolve(), policy_contract=str(path))
            worker.wait(timeout=20)
            self.assertEqual("finished", journal.inspect_current(directory, "bound-test")["status"])
        runner_path = Path(__file__).resolve().parents[1] / "ship_run.py"
        spec = importlib.util.spec_from_file_location("ship_status_binding_test", runner_path)
        runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runner)
        with patch.object(runner, "supervisor_module", return_value=supervisor), \
             patch.object(supervisor, "status", return_value=result), \
             patch.object(supervisor.workflow, "review_budget_status", return_value=budget):
            status = runner.main(["status", "--contract", str(path)])
        self.assertEqual("resume", status["diagnosis"]["next_action"])

    def test_direct_resume_must_not_read_excluded_retargeted_contract(self):
        path = Path(self.contract).resolve()
        private = path.parent / "private.json"
        private.write_text("{}")
        policy = ((str(path.parent), (private.name,)),)
        path.unlink()
        path.symlink_to(private)
        runner_path = Path(__file__).resolve().parents[1] / "ship_run.py"
        spec = importlib.util.spec_from_file_location("ship_resume_policy_test", runner_path)
        runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runner)
        opened = []
        original_open = builtins.open

        def capture_open(candidate, *args, **kwargs):
            if isinstance(candidate, (str, Path)) and Path(candidate).resolve() == private:
                opened.append(str(candidate))
            return original_open(candidate, *args, **kwargs)

        with patch("builtins.open", side_effect=capture_open):
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                runner.resume(supervisor, path, inherited_policy=policy)
            self.assertEqual([], opened)
            with patch.object(runner, "supervisor_module", return_value=supervisor):
                with self.assertRaisesRegex(ValueError, "Symlinked contract requires reconciliation"):
                    runner.main(["resume", "--contract", str(path)])
            self.assertEqual([], opened, "Direct resume opened a path retargeted to excluded content")

    def test_direct_recoveries_must_not_read_excluded_retargeted_contract(self):
        path = Path(self.contract).resolve()
        private = path.parent / "private.json"
        private.write_text("{}")
        policy = ((str(path.parent), (private.name,)),)
        path.unlink()
        path.symlink_to(private)
        runner_path = Path(__file__).resolve().parents[1] / "ship_run.py"
        spec = importlib.util.spec_from_file_location("ship_recovery_policy_test", runner_path)
        runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runner)
        opened = []
        original_open = builtins.open

        def capture_open(candidate, *args, **kwargs):
            if isinstance(candidate, (str, Path)) and Path(candidate).resolve() == private:
                opened.append(str(candidate))
            return original_open(candidate, *args, **kwargs)

        with patch("builtins.open", side_effect=capture_open):
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                workflow.contract(path, inherited_policy=policy)
            self.assertEqual([], opened)
            for command in (["recover-preflight", "--repo", "api", "--reason", "fixed"],
                            ["recover", "--blocker", "recovery-probe-" + "0" * 64, "--reason", "fixed"]):
                with self.assertRaisesRegex(ValueError, "Symlinked contract requires reconciliation"):
                    runner.main([*command, "--contract", str(path)])
            self.assertEqual([], opened, "Direct recovery opened excluded content")

    def test_stop_preserves_existing_symlinked_contract_path(self):
        path = Path(self.contract).resolve()
        target = path.parent / "original-contract.json"
        path.rename(target)
        path.symlink_to(target)
        runner_path = Path(__file__).resolve().parents[1] / "ship_run.py"
        spec = importlib.util.spec_from_file_location("ship_stop_legacy_symlink_test", runner_path)
        runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runner)
        with patch.object(runner, "supervisor_module") as supervisor:
            supervisor.return_value.stop.return_value = {"status": "stopping"}
            self.assertEqual({"status": "stopping"}, runner.main(["stop", "--contract", str(path)]))
            supervisor.return_value.stop.assert_called_once_with(path)

    def test_bound_recover_cli_refuses_retargeted_contract_before_read(self):
        path = Path(self.contract).resolve()
        private = path.parent / "private.json"
        private.write_text("{}")
        path.unlink()
        path.symlink_to(private)
        runner_path = Path(__file__).resolve().parents[1] / "ship_run.py"
        spec = importlib.util.spec_from_file_location("ship_bound_recovery_policy_test", runner_path)
        runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runner)
        repositories = [{"id": "api", "path": str(self.repo.resolve())}]
        policy = {"read_excludes": {}, "inherited_read_policy": {
            "repo_paths": {"run": str(path.parent)}, "read_excludes": {"run": [private.name]}}}
        binding = ["--contract", str(path), "--contract-sha256", "0" * 64,
                   "--controller-config-sha256", "0" * 64, "--repositories", json.dumps(repositories),
                   "--read-policy", json.dumps(policy)]
        opened, original_open = [], builtins.open
        def capture_open(candidate, *args, **kwargs):
            if isinstance(candidate, (str, Path)) and Path(candidate).resolve() == private:
                opened.append(str(candidate))
            return original_open(candidate, *args, **kwargs)
        with patch("builtins.open", side_effect=capture_open):
            for command in (["recover", "--blocker", "recovery-probe-" + "0" * 64, "--reason", "fixed"],
                            ["recover-preflight", "--repo", "api", "--reason", "fixed"]):
                with self.assertRaises((ValueError, OSError)):
                    runner.main([*command, *binding])
            self.assertEqual([], opened, "Bound recovery opened excluded content")

    def test_new_sidecar_cannot_retroactively_bind_historical_result(self):
        path = Path(self.contract).resolve()
        expected = workflow.sha(path)
        directory = self.run.resolve() / "operations"
        directory.mkdir()
        journal = supervisor.journal
        command = [sys.executable, "-c", "print('done')"]
        journal.execute(directory, "historical", command, self.repo.resolve(), policy_contract=str(path))
        with workflow.state.controller_binding.scope(path, (), expected):
            record = journal.worker_binding_record("historical", workflow.state.controller_binding.current())
            journal.publish(directory / "historical-worker-binding.json", record, policy_contract=str(path))
            observed = journal.inspect_current(directory, "historical")
            with self.assertRaisesRegex(ValueError, "worker request is missing"):
                journal.start_worker(directory, "historical", command, self.repo.resolve(), policy_contract=str(path))
        self.assertEqual(("uncertain", "unverified"), (observed["status"], observed["binding_status"]))
        self.assertEqual("finished", observed["observation"]["status"])

    def test_recorded_handoff_failure_blocks_current_operation_without_retry(self):
        path = Path(self.contract).resolve()
        directory = self.run.resolve() / "operations"
        directory.mkdir()
        journal = supervisor.journal
        journal.execute(directory, "handoff", [sys.executable, "-c", "pass"], self.repo.resolve())
        marker = directory / "handoff-handoff-failure.json"
        journal.publish(marker, {"schema_version": 1, "id": "handoff",
            "intent_sha256": workflow.sha(directory / "handoff-intent.json"), "reason": "pipe closed"})
        with workflow.state.controller_binding.scope(path, (), workflow.sha(path)):
            observed = journal.inspect_current(directory, "handoff")
        self.assertEqual(("uncertain", "unverified"), (observed["status"], observed["binding_status"]))
        self.assertIn("handoff failed", observed["binding_reason"])
        self.assertEqual("finished", observed["observation"]["status"])

    def test_interrupted_handoff_requires_confirmation_before_reconciliation(self):
        path = Path(self.contract).resolve()
        directory = self.run.resolve() / "operations"
        directory.mkdir()
        identifier = "auto-gates-handoff"
        journal = supervisor.journal
        binding_context = workflow.state.controller_binding
        with binding_context.scope(path, (), workflow.sha(path)):
            binding = binding_context.current()
            marker = directory / (identifier + "-worker-binding.json")
            journal.publish(marker, journal.worker_binding_record(identifier, binding), policy_contract=str(path))
            digest = workflow.sha(marker)
            journal.publish(directory / (identifier + "-worker-request.json"),
                            {"worker_binding_sha256": digest}, policy_contract=str(path))
            intent_path = directory / (identifier + "-intent.json")
            journal.publish(intent_path, {"worker_binding_sha256": digest, "binding_handoff_required": True},
                            policy_contract=str(path))
            interrupted = journal.inspect_current(directory, identifier)
            self.assertEqual(("uncertain", "unverified"), (interrupted["status"], interrupted["binding_status"]))
            self.assertIn("handoff was not confirmed", interrupted["binding_reason"])
            confirmation = {"schema_version": 1, "id": identifier, "intent_sha256": workflow.sha(intent_path),
                            "binding_sha256": journal.worker_binding_record(identifier, binding)["binding_sha256"]}
            journal.publish(directory / (identifier + "-handoff-complete.json"), confirmation, policy_contract=str(path))
            observed = journal.inspect_current(directory, identifier)
            self.assertEqual("uncertain", observed["status"])
            self.assertNotIn("binding_status", observed)
        unbound = journal.inspect_current(directory, identifier)
        self.assertEqual(("uncertain", "unverified"), (unbound["status"], unbound["binding_status"]))
        self.assertIn("original controller binding", unbound["binding_reason"])

    def test_confirmed_preflight_failure_can_be_observed_without_handoff(self):
        path = Path(self.contract).resolve()
        directory = self.run.resolve() / "operations"
        directory.mkdir()
        identifier = "auto-preflight-predispatch"
        journal = supervisor.journal
        with workflow.state.controller_binding.scope(path, (), workflow.sha(path)):
            binding = journal.worker_binding_record(identifier, workflow.state.controller_binding.current())
            binding_path = directory / (identifier + "-worker-binding.json")
            journal.publish(binding_path, binding, policy_contract=str(path))
            digest = workflow.sha(binding_path)
            journal.publish(directory / (identifier + "-worker-request.json"), {"worker_binding_sha256": digest},
                            policy_contract=str(path))
            intent_path = directory / (identifier + "-intent.json")
            journal.publish(intent_path, {"worker_binding_sha256": digest, "binding_handoff_required": True},
                            policy_contract=str(path))
            stdout = directory / (identifier + "-stdout")
            stderr = directory / (identifier + "-stderr")
            stdout.write_bytes(b"")
            stderr.write_bytes(b"")
            journal.publish(directory / (identifier + "-result.json"), {"schema_version": 1, "id": identifier,
                "intent_sha256": workflow.sha(intent_path), "exit_code": None,
                "error": "Agent preflight failed: fixture", "stdout_sha256": workflow.sha(stdout),
                "stderr_sha256": workflow.sha(stderr)}, policy_contract=str(path))
            self.assertEqual("finished", journal.inspect_current(directory, identifier)["status"])
            source = Path(journal.__file__).with_name("check_handoff_evidence.py")
            spec = importlib.util.spec_from_file_location("test_predispatch_handoff", source)
            handoff = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(handoff)
            sealed = handoff.paths(path, workflow.contract(str(path)), identifier, workflow=workflow)
            self.assertIn(str(directory / (identifier + "-result.json")), sealed)
            self.assertIn(str(stdout), sealed)
            (directory / (identifier + "-process.json")).write_text("{}")
            observed = journal.inspect_current(directory, identifier)
            self.assertEqual(("uncertain", "unverified"), (observed["status"], observed["binding_status"]))
            with self.assertRaisesRegex(ValueError, "process evidence"):
                handoff.paths(path, workflow.contract(str(path)), identifier, workflow=workflow)

    def test_current_operation_guards_binding_artifacts_before_any_journal_read(self):
        path = Path(self.contract).resolve()
        directory = self.run.resolve() / "operations"
        directory.mkdir()
        policy = ((str(directory), ("excluded-worker-binding.json",)),)
        journal = supervisor.journal
        with workflow.state.controller_binding.scope(path, policy, workflow.sha(path)), \
             patch.object(journal, "read_at", side_effect=AssertionError("journal read before guard")) as read:
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                journal.inspect_current(directory, "excluded")
            read.assert_not_called()

    def test_bound_check_intent_cannot_omit_handoff_requirement(self):
        path = Path(self.contract).resolve()
        directory = self.run.resolve() / "operations"
        directory.mkdir()
        identifier = "auto-preflight-inconsistent"
        (directory / (identifier + "-intent.json")).write_text(json.dumps({
            "schema_version": 1, "id": identifier, "worker_binding_sha256": "0" * 64}))
        source = Path(supervisor.journal.__file__).with_name("check_handoff_evidence.py")
        spec = importlib.util.spec_from_file_location("test_inconsistent_handoff", source)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with self.assertRaisesRegex(ValueError, "lacks its required handoff"):
            module.seals(path, workflow.contract(str(path)), identifier, workflow=workflow)

    def test_concurrent_worker_waits_for_complete_request_publication(self):
        path = Path(self.contract).resolve()
        expected = workflow.sha(path)
        directory = self.run.resolve() / "operations"
        directory.mkdir()
        journal = supervisor.journal
        lock = os.open(directory / "pending.lock", os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, lock)
        fcntl.flock(lock, fcntl.LOCK_EX)
        binding = workflow.state.controller_binding
        with binding.scope(path, (), expected):
            for publish_binding in (False, True):
                if publish_binding:
                    journal.publish(directory / "pending-worker-binding.json",
                                    journal.worker_binding_record("pending", binding.current()), policy_contract=str(path))
                self.assertIsNone(journal.start_worker(directory, "pending", [sys.executable, "-c", "pass"],
                                                       self.repo.resolve(), policy_contract=str(path)))
                self.assertFalse((directory / "pending-worker-request.json").exists())

    def test_worker_launch_validation_accepts_legacy_and_seals_new_binding(self):
        path = Path(self.contract).resolve()
        directory = self.run.resolve() / "operations"
        directory.mkdir()
        journal = supervisor.journal
        expected = {"schema_version": 1, "id": "worker", "argv": ["test"], "cwd": str(self.repo.resolve()),
                    "stdin_sha256": None, "locks": [], "policy_contract": str(path)}
        launch_path = directory / "worker-worker-request.json"
        self.assertTrue(journal.worker_launch_matches(expected, expected, launch_path))
        with workflow.state.controller_binding.scope(path, (), workflow.sha(path)):
            record = journal.worker_binding_record("worker", workflow.state.controller_binding.current())
            marker = directory / "worker-worker-binding.json"
            journal.publish(marker, record, policy_contract=str(path))
            launch = {**expected, "worker_binding_sha256": journal.file_sha256(marker)}
            self.assertTrue(journal.worker_launch_matches(launch, expected, launch_path))
            marker.write_bytes(marker.read_bytes() + b" ")
            self.assertFalse(journal.worker_launch_matches(launch, expected, launch_path))
            marker.unlink()
            forged = {**record, "binding_sha256": "0" * 64}
            journal.publish(marker, forged, policy_contract=str(path))
            forged_launch = {**expected, "worker_binding_sha256": journal.file_sha256(marker)}
            self.assertFalse(journal.worker_launch_matches(forged_launch, expected, launch_path))
            marker.unlink()
            forged = {**record, "contract_sha256": "0" * 64}
            journal.publish(marker, forged, policy_contract=str(path))
            forged_launch = {**expected, "worker_binding_sha256": journal.file_sha256(marker)}
            self.assertFalse(journal.worker_launch_matches(forged_launch, expected, launch_path, live=False))

    def test_historical_launch_respects_inherited_exclusion_before_reading_binding(self):
        path = Path(self.contract).resolve()
        directory = self.run.resolve() / "operations"
        directory.mkdir()
        journal = supervisor.journal
        expected = {"schema_version": 1, "id": "worker", "argv": ["test"], "cwd": str(self.repo.resolve()),
                    "stdin_sha256": None, "locks": [], "policy_contract": str(path)}
        marker = directory / "worker-worker-binding.json"
        with workflow.state.controller_binding.scope(path, (), workflow.sha(path)):
            record = journal.worker_binding_record("worker", workflow.state.controller_binding.current())
            journal.publish(marker, record, policy_contract=str(path))
        launch = {**expected, "worker_binding_sha256": workflow.sha(marker)}
        policy = ((str(directory), (marker.name,)),)
        with patch.object(journal, "read", side_effect=AssertionError("binding opened before guard")) as read:
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                journal.worker_launch_matches(launch, expected, directory / "worker-worker-request.json",
                                              inherited_policy=policy, expected_sha256=workflow.sha(path))
            read.assert_not_called()
        strict = ((str(self.repo.resolve()), ("private",)),)
        with workflow.state.controller_binding.scope(path, strict, workflow.sha(path)):
            self.assertFalse(journal.worker_launch_matches(launch, expected, directory / "worker-worker-request.json"))
            self.assertTrue(journal.worker_launch_matches(launch, expected, directory / "worker-worker-request.json",
                                                          live=False))

    def test_sealed_agent_evidence_checks_controller_binding_identity(self):
        path = Path(self.contract).resolve()
        directory = path.parent / "operations"
        directory.mkdir()
        identifier = "sealed-worker"
        spec = importlib.util.spec_from_file_location("test_sealed_agent_evidence",
            Path(supervisor.journal.__file__).with_name("agent_operation_evidence.py"))
        evidence = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(evidence)
        suffixes = ("-dispatch.json", "-task.json", "-role.json", "-intent.json", "-stdout", "-stderr",
                    "-result.json", "-worker-request.json", "-worker-binding.json")
        for suffix in suffixes:
            (directory / (identifier + suffix)).write_text("{}")
        binding_path = directory / (identifier + "-worker-binding.json")
        with workflow.state.controller_binding.scope(path, (), workflow.sha(path)):
            record = supervisor.journal.worker_binding_record(identifier, workflow.state.controller_binding.current())
            def seal(record):
                binding_path.write_text(json.dumps(record))
                digest = workflow.sha(binding_path)
                for suffix in ("-intent.json", "-worker-request.json"):
                    (directory / (identifier + suffix)).write_text(json.dumps({"worker_binding_sha256": digest}))
                hashes = {str(directory / (identifier + suffix)): workflow.sha(directory / (identifier + suffix))
                          for suffix in suffixes}
                return {"phase_id": identifier, "agent_operation_path": str(directory / (identifier + "-task.json")),
                        "agent_operation_artifact_hashes": hashes}
            end = seal(record)
            self.assertEqual(len(suffixes), len(evidence.sealed_paths(path, {}, end, state=workflow.state,
                                                                     read_policy=lambda _: (), require=workflow.require)))
            stricter = ((str(self.repo.resolve()), ("private",)),)
            with workflow.state.controller_binding.scope(path, stricter, workflow.sha(path)):
                self.assertEqual(len(suffixes), len(evidence.sealed_paths(path, {}, end, state=workflow.state,
                    read_policy=lambda _: stricter, require=workflow.require)))
            intent_path = directory / (identifier + "-intent.json")
            original_intent = intent_path.read_bytes()
            loads = json.loads
            changed = []
            def replace_after_hash(content, *args, **kwargs):
                if not changed:
                    intent_path.write_text('{}')
                    changed.append(True)
                return loads(content, *args, **kwargs)
            with patch.object(evidence.json, "loads", side_effect=replace_after_hash):
                self.assertEqual(len(suffixes), len(evidence.sealed_paths(path, {}, end, state=workflow.state,
                    read_policy=lambda _: (), require=workflow.require)))
            self.assertTrue(changed)
            with self.assertRaisesRegex(ValueError, "artifact changed"):
                evidence.sealed_paths(path, {}, end, state=workflow.state, read_policy=lambda _: (), require=workflow.require)
            intent_path.write_bytes(original_intent)
            forged = seal({**record, "contract_sha256": "0" * 64})
            with self.assertRaisesRegex(ValueError, "Invalid agent operation controller binding"):
                evidence.sealed_paths(path, {}, forged, state=workflow.state, read_policy=lambda _: (),
                                      require=workflow.require)


if __name__ == "__main__":
    unittest.main()
