"""Independent slicer operations are bound to their actual host response."""

import importlib.util
import fcntl
import hashlib
import copy
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch


HERE = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("ship_test_autonomous_slicer", HERE / "lib/autonomous_slicer.py")
slicer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(slicer)
planner = slicer.planner_module()
candidate_spec = importlib.util.spec_from_file_location("ship_test_slicer_candidate", HERE / "lib/autonomous_slicer_candidate.py")
candidate_module = importlib.util.module_from_spec(candidate_spec)
candidate_spec.loader.exec_module(candidate_module)


class AutonomousSlicerTests(unittest.TestCase):
    # Each detached end-to-end run has its own isolated project; keep long
    # tests in separate workers so the complete suite can use its job limit.
    ship_test_batch_size = 1
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ["SHIP_TEST_TMPDIR"], prefix="slicer-auto-")
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name).resolve()
        self.project, self.repo = root / "project", root / "repo"
        self.repo.mkdir()
        (self.repo / "source.txt").write_text("source\n")
        (self.project / ".agents/workflows").mkdir(parents=True)
        (self.project / ".agents/workflows/ship-fix").symlink_to(HERE, target_is_directory=True)
        source = HERE.parents[1]
        shutil.copytree(source / "roles", self.project / ".agents/roles")
        shutil.copytree(source / "platforms", self.project / ".agents/platforms")
        shutil.copy(source / "install/templates/agent-models.yaml", self.project / ".agents/agent-models.yaml")
        sync = subprocess.run([sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/agent_models.py",
                               "sync", "--host", "codex"], cwd=self.project, capture_output=True, text=True)
        self.assertEqual(0, sync.returncode, sync.stderr)
        self.executable, self.response = self.project / "codex", self.project / "response.json"
        self.executable.write_text('#!' + sys.executable + '\nimport json,pathlib,sys\n'
            'prompt=sys.stdin.read()\nanswer=pathlib.Path(' + repr(str(self.response)) + ').read_text()\n'
            'for e in [{"type":"thread.started","thread_id":"slicer-1"},'
            '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
            '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n')
        self.executable.chmod(0o755)
        policy = {"read_excludes": {}, "inherited_read_policy": None}
        repositories = [{"id": "api", "path": str(self.repo)}]
        self.context = planner.context_module.build(self.project, "fix", "Fix the original behavior",
                                                            repositories, policy)
        self.approved_at = "2026-01-01T00:00:00Z"
        proposal = {"schema_version": 1, "source_sha256": self.context["source_sha256"], "contract": {
            "criteria": [{"id": "fix.ac-1", "repos": ["api"], "mandatory": True, "kind": "static",
                          "requirement": "fix behavior", "source": "request", "verification": "inspect source",
                          "environment": "fixture", "data_scope": "original case"}],
            "required_gates": {"api": [{"id": "gate.tests", "kind": "empirical", "argv": [sys.executable, "-c", "pass"],
                                           "verification": "tests pass"}]},
            "pre_review_checks": {"api": [{"id": "early.tests", "kind": "empirical", "argv": [sys.executable, "-c", "pass"],
                                              "verification": "tests pass"}]},
            "preflight_checks": {"api": [{"id": "env.check", "kind": "empirical", "argv": [sys.executable, "-c", "pass"],
                                             "verification": "environment ready"}]},
            "prerequisites": [], "cross_repo_contracts": [], "budget_work_items": {"api": "work-1"},
            "acceptance": {"original_scenario": "original case", "expected_behavior": "correct output", "non_goals": "none",
                           "mode": "improvement", "criterion_ids": ["fix.ac-1"]}},
            "scopes": {"api": {"scope": [], "source_scope": ["source.txt"], "excludes": []}}}
        self.planner_proposal = proposal
        run = self.project / "plans/.fix-runs/future-run"
        self.base_candidate = planner.context_module.prepare.proposal_module.compile_candidate(
            str(self.project), str(run), "fix", self.context["original_request"], "implement", self.approved_at,
            repositories, {"api": ["logic", "wiring"]}, policy, proposal)
        self.candidate = self.base_candidate["contract"]
        self.proposal = {"repo": "api", "recommendation": "single", "reason": "tightly coupled", "max_parallel": 1,
                         "slices": [{"id": "s1"}], "cross_slice_criteria": [], "unknowns": [], "risks": []}
        self.response.write_text(json.dumps(self.proposal))

    def advance(self):
        return slicer.advance(self.project, self.context, self.candidate, "api", "codex", str(self.executable),
                              authorization="implement", approved_at=self.approved_at)

    def candidate_bundle(self):
        run = self.project / "plans/.fix-runs/future-run"
        return run, self.base_candidate

    def test_slicer_operation_is_rejoined_and_bound_to_observed_output(self):
        result = self.advance()
        deadline = time.monotonic() + 60
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            time.sleep(.05)
            result = self.advance()
        self.assertEqual("proposed", result["status"], result)
        self.assertEqual("slicer-1", result["session_id"])
        self.assertEqual(self.proposal, json.loads(Path(result["proposal_path"]).read_text()))
        self.assertEqual(result, self.advance())
        audited = slicer.audit(self.project, self.context, self.candidate, "api", result["operation_dir"], result["phase_id"])
        self.assertEqual(self.proposal, audited["proposal"])
        role = self.project / ".codex/agents/slicer.toml"
        role.write_text(role.read_text() + "\n# later configuration change\n")
        self.assertEqual("proposed", self.advance()["status"])
        self.assertEqual("proposed", slicer.audit(self.project, self.context, self.candidate, "api",
                                                   result["operation_dir"], result["phase_id"])["status"])
        output = Path(result["operation_dir"]) / (result["phase_id"] + "-stdout")
        output.write_text("tampered")
        with self.assertRaises(ValueError):
            slicer.audit(self.project, self.context, self.candidate, "api", result["operation_dir"], result["phase_id"])

    def test_slicer_retries_invalid_response_without_changing_the_input(self):
        marker = self.project / "first-attempt"
        code = self.executable.read_text().replace(
            'answer=pathlib.Path(' + repr(str(self.response)) + ').read_text()\n',
            'marker=pathlib.Path(' + repr(str(marker)) + ')\n'
            'answer=pathlib.Path(' + repr(str(self.response)) + ').read_text() if marker.exists() else "invalid"\n'
            'marker.touch()\n')
        self.executable.write_text(code)
        result = self.advance()
        deadline = time.monotonic() + 60
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            time.sleep(.05)
            result = self.advance()
        self.assertEqual("proposed", result["status"], result)
        self.assertEqual(1, result["technical_retries_used"])
        self.assertEqual(self.proposal, result["proposal"])
        self.assertEqual("proposed", slicer.audit(self.project, self.context, self.candidate, "api",
                                                   result["operation_dir"], result["phase_id"])["status"])

    def test_slicer_does_not_hide_reported_blocker_when_host_exits_nonzero(self):
        self.response.write_text(json.dumps({"status": "blocked", "reason": "missing permission"}))
        self.executable.write_text(self.executable.read_text() + "sys.exit(9)\n")
        result = self.advance()
        deadline = time.monotonic() + 60
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            time.sleep(.05)
            result = self.advance()
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("missing permission", result["reason"])
        self.assertEqual(0, result["technical_retries_used"])
        self.assertFalse((Path(result["operation_dir"]) / "slicer-retry-1-intent.json").exists())

    def test_slicer_recovers_complete_output_when_result_publication_is_lost(self):
        result = self.advance()
        deadline = time.monotonic() + 60
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            time.sleep(.05)
            result = self.advance()
        self.assertEqual("proposed", result["status"], result)
        directory = Path(result["operation_dir"])
        (directory / (result["phase_id"] + "-result.json")).unlink()
        recovered = self.advance()
        self.assertEqual("proposed", recovered["status"], recovered)
        self.assertTrue(recovered["process_exit_unknown"])
        self.assertEqual(result["phase_id"], recovered["phase_id"])
        self.assertEqual("proposed", slicer.audit(self.project, self.context, self.candidate, "api",
                                                   directory, recovered["phase_id"])["status"])

    def test_candidate_binds_observed_slices_before_lifecycle_publication(self):
        self.proposal.update(recommendation="sliced", max_parallel=2, cross_slice_criteria=["fix.ac-1"], slices=[
            {"id": "one", "title": "one", "contributions": [{"criterion_id": "fix.ac-1", "part": "first"}],
             "write_scope": ["one.txt"], "depends_on": [], "interfaces": [], "targeted_checks": [],
             "resources": [], "parallel_allowed": True},
            {"id": "two", "title": "two", "contributions": [{"criterion_id": "fix.ac-1", "part": "second"}],
             "write_scope": ["two.txt"], "depends_on": [], "interfaces": [], "targeted_checks": [],
             "resources": [], "parallel_allowed": True}])
        self.response.write_text(json.dumps(self.proposal))
        result = self.advance()
        deadline = time.monotonic() + 60
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            time.sleep(.05)
            result = self.advance()
        self.assertEqual("proposed", result["status"], result)
        run, base = self.candidate_bundle()
        assembled = candidate_module.assemble(self.project, run, self.context, base, {"api": result})
        schedule = json.loads(assembled["slicer_schedules"]["api"]["content"])
        self.assertEqual(1, schedule["max_parallel"])
        self.assertEqual(self.proposal["slices"], schedule["slices"])
        self.assertTrue(assembled["contract"]["telemetry_policy"]["agent_slice_implementation_required"])
        self.assertEqual(assembled["contract_sha256"], assembled["scope_descriptors"]["api"]["contract_sha256"])
        self.assertEqual(assembled["bootstrap_sha256"], slicer.state.digest(assembled["bootstrap_binding"]))
        self.assertFalse(run.exists())
        workflow = planner.context_module.prepare.existing.workflow
        def validate(draft):
            return candidate_module.validate(run / "contract.json", assembled["contract"], guard_path=workflow.guard_path,
                guarded_resolve=workflow.guarded_resolve,
                guarded_load=workflow.guarded_load, guarded_sha=workflow.guarded_sha, guarded_exists=workflow.guarded_exists,
                require=workflow.require, draft=draft)
        self.assertTrue(validate(True))
        schedule_path = Path(assembled["slicer_schedules"]["api"]["path"])
        schedule_path.parent.mkdir(parents=True)
        schedule_path.write_bytes(assembled["slicer_schedules"]["api"]["content"])
        self.assertIn(str(schedule_path), validate(False))
        output = Path(result["operation_dir"]) / (result["phase_id"] + "-stdout")
        output.write_text("tampered")
        with self.assertRaises(ValueError):
            candidate_module.assemble(self.project, run, self.context, base, {"api": result})
        with self.assertRaises(ValueError):
            validate(False)

    def test_sliced_candidate_publishes_and_contract_rechecks_slicer_evidence(self):
        self.proposal.update(recommendation="sliced", max_parallel=1, cross_slice_criteria=["fix.ac-1"], slices=[
            {"id": "one", "title": "one", "contributions": [{"criterion_id": "fix.ac-1", "part": "first"}],
             "write_scope": ["one.txt"], "depends_on": [], "interfaces": [], "targeted_checks": [],
             "resources": [], "parallel_allowed": False},
            {"id": "two", "title": "two", "contributions": [{"criterion_id": "fix.ac-1", "part": "second"}],
             "write_scope": ["two.txt"], "depends_on": ["one"], "interfaces": [], "targeted_checks": [],
             "resources": [], "parallel_allowed": False}])
        self.response.write_text(json.dumps(self.proposal))
        result = self.advance()
        deadline = time.monotonic() + 60
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            time.sleep(.05)
            result = self.advance()
        run, base = self.candidate_bundle()
        resolved = candidate_module.resolve(self.project, run, self.context, base, "codex", str(self.executable))
        self.assertEqual("ready", resolved["status"], resolved)
        candidate = resolved["candidate"]
        initialized = subprocess.run([sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_state.py",
            "init-run", "--run-dir", str(run), "--workflow", "fix", "--repo", "api", "--description",
            self.context["original_request"], "--autonomy-bootstrap-sha256", candidate["bootstrap_sha256"],
            "--autonomy-bootstrap-approved-at", self.approved_at, "--autonomy-bootstrap-authorization", "implement"],
            cwd=self.project, capture_output=True, text=True)
        self.assertEqual(0, initialized.returncode, initialized.stderr)
        publication = planner.context_module.prepare.publication
        published = publication.publish_candidate(self.project, run, candidate)
        self.assertEqual("prepared", published["status"])
        self.assertEqual(published, publication.publish_candidate(self.project, run, candidate))
        workflow = planner.context_module.prepare.existing.workflow
        value = workflow.contract(str(run / "contract.json"))
        alias = self.project.parent / "project-alias"
        alias.symlink_to(self.project, target_is_directory=True)
        self.assertEqual(value["run_id"], workflow.contract(str(alias / "plans/.fix-runs/future-run/contract.json"))["run_id"])
        _, plan = workflow.checked_slice_schedule(value, "api", value["slice_schedules"]["api"]["path"])
        self.assertEqual([["one"], ["two"]], plan["groups"])
        output = Path(result["operation_dir"]) / (result["phase_id"] + "-stdout")
        output.write_text("tampered")
        with self.assertRaises(ValueError):
            workflow.contract(str(run / "contract.json"))

    def test_slicer_cycle_is_rejected_before_run_creation(self):
        self.proposal.update(recommendation="sliced", cross_slice_criteria=["fix.ac-1"], slices=[
            {"id": "one", "title": "one", "contributions": [{"criterion_id": "fix.ac-1", "part": "first"}],
             "write_scope": ["one.txt"], "depends_on": ["two"], "interfaces": [], "targeted_checks": [],
             "resources": [], "parallel_allowed": False},
            {"id": "two", "title": "two", "contributions": [{"criterion_id": "fix.ac-1", "part": "second"}],
             "write_scope": ["two.txt"], "depends_on": ["one"], "interfaces": [], "targeted_checks": [],
             "resources": [], "parallel_allowed": False}])
        self.response.write_text(json.dumps(self.proposal))
        run, base = self.candidate_bundle()
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            try:
                result = candidate_module.resolve(self.project, run, self.context, base, "codex", str(self.executable))
            except ValueError as error:
                self.assertIn("dependencies contain a cycle", str(error))
                break
            self.assertIn(result["status"], {"running", "uncertain"})
            time.sleep(.05)
        else:
            self.fail("Slicer did not return a validated recommendation")
        self.assertFalse(run.exists())

    def test_slicer_revises_invalid_schedule_even_when_planner_candidate_is_unchanged(self):
        slices = [
            {"id": "one", "title": "one", "contributions": [{"criterion_id": "fix.ac-1", "part": "first"}],
             "write_scope": ["one.txt"], "depends_on": ["two"], "interfaces": [], "targeted_checks": [],
             "resources": [], "parallel_allowed": False},
            {"id": "two", "title": "two", "contributions": [{"criterion_id": "fix.ac-1", "part": "second"}],
             "write_scope": ["two.txt"], "depends_on": ["one"], "interfaces": [], "targeted_checks": [],
             "resources": [], "parallel_allowed": False}]
        self.proposal.update(recommendation="sliced", cross_slice_criteria=["fix.ac-1"], slices=slices)
        self.response.write_text(json.dumps(self.proposal))
        run, base = self.candidate_bundle()
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            try:
                result = candidate_module.resolve(self.project, run, self.context, base, "codex", str(self.executable))
            except ValueError as error:
                self.assertIn("dependencies contain a cycle", str(error))
                break
            self.assertIn(result["status"], {"running", "uncertain"})
            time.sleep(.05)
        else:
            self.fail("Slicer did not return the invalid schedule")
        first_dir = result["operation_dir"]
        self.proposal["slices"][0]["depends_on"] = []
        self.response.write_text(json.dumps(self.proposal))
        feedback = {"reason": "Slicer validation failed: Slice dependencies contain a cycle",
                    "previous_proposal": self.planner_proposal}
        while time.monotonic() < deadline:
            result = candidate_module.resolve(self.project, run, self.context, base, "codex", str(self.executable),
                                              revision=1, feedback=feedback)
            if result["status"] == "ready":
                break
            self.assertIn(result["status"], {"running", "uncertain"})
            time.sleep(.05)
        self.assertEqual("ready", result["status"], result)
        binding = result["candidate"]["contract"]["autonomous_slicer_bindings"]["api"]
        self.assertEqual(1, binding["revision"])
        self.assertNotEqual(first_dir, binding["operation_dir"])
        prompt = slicer.prompt_for(self.project, self.context, self.candidate, "api", Path(binding["operation_dir"]),
                                   revision=1, feedback=feedback)
        task = json.loads((Path(binding["operation_dir"]) / "slicer-bootstrap.json").read_text())
        self.assertIn("dependencies contain a cycle", prompt)
        self.assertEqual(hashlib.sha256(prompt.encode()).hexdigest(), task["prompt_sha256"])
        self.assertFalse(run.exists())

    def test_prepare_rejoins_slicer_and_creates_bound_contract(self):
        self.proposal.update(recommendation="sliced", max_parallel=1, cross_slice_criteria=["fix.ac-1"], slices=[
            {"id": "one", "title": "one", "contributions": [{"criterion_id": "fix.ac-1", "part": "first"}],
             "write_scope": ["one.txt"], "depends_on": [], "interfaces": [], "targeted_checks": [],
             "resources": [], "parallel_allowed": False},
            {"id": "two", "title": "two", "contributions": [{"criterion_id": "fix.ac-1", "part": "second"}],
             "write_scope": ["two.txt"], "depends_on": ["one"], "interfaces": [], "targeted_checks": [],
             "resources": [], "parallel_allowed": False}])
        self.response.write_text(json.dumps(self.proposal))
        self.planner_proposal["slicing"] = ["api"]
        proposal_path = self.project / "planner-proposal.json"
        proposal_path.write_text(json.dumps(self.planner_proposal))
        run, _ = self.candidate_bundle()
        preparation = planner.context_module.prepare
        def resolver(candidate):
            return candidate_module.resolve(self.project, run, self.context, candidate, "codex", str(self.executable))
        def advance():
            return preparation.prepare(self.project, run, "fix", self.context["original_request"], "implement",
                self.approved_at, self.context["repositories"], self.context["read_policy"], proposal_path,
                slicer_resolver=resolver, require_automatable_checks=True)
        result = advance()
        deadline = time.monotonic() + 60
        while result.get("stage") == "slicer" and result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            self.assertFalse(run.exists())
            time.sleep(.05)
            result = advance()
        self.assertEqual("prepared", result["status"], result)
        workflow = preparation.existing.workflow
        contract = workflow.contract(result["contract_path"])
        self.assertEqual([["one"], ["two"]], workflow.checked_slice_schedule(
            contract, "api", contract["slice_schedules"]["api"]["path"])[1]["groups"])
        self.assertEqual(result["contract_path"], advance()["contract_path"])

    def test_prepare_initializes_independent_repositories_before_sliced_work(self):
        worker_repo = self.repo.parent / "worker"
        worker_repo.mkdir()
        (worker_repo / "worker.txt").write_text("worker\n")
        repositories = [{"id": "api", "path": str(self.repo)}, {"id": "worker", "path": str(worker_repo)}]
        policy = self.context["read_policy"]
        context = planner.context_module.build(self.project, "fix", self.context["original_request"], repositories, policy)
        proposal = copy.deepcopy(self.planner_proposal)
        proposal["source_sha256"] = context["source_sha256"]
        proposal["slicing"] = ["api"]
        proposal["contract"]["independent_repos"] = True
        second = copy.deepcopy(proposal["contract"]["criteria"][0])
        second.update(id="fix.ac-2", repos=["worker"], requirement="fix worker behavior")
        proposal["contract"]["criteria"].append(second)
        proposal["contract"]["acceptance"]["criterion_ids"].append("fix.ac-2")
        proposal["contract"]["budget_work_items"]["worker"] = "work-2"
        for group in ("required_gates", "pre_review_checks", "preflight_checks"):
            proposal["contract"][group]["worker"] = copy.deepcopy(proposal["contract"][group]["api"])
        proposal["scopes"]["worker"] = {"scope": [], "source_scope": ["worker.txt"], "excludes": []}
        proposal_path = self.project / "multi-proposal.json"
        proposal_path.write_text(json.dumps(proposal))
        api = {"repo": "api", "recommendation": "sliced", "reason": "two behaviors", "max_parallel": 1,
               "unknowns": [], "risks": [], "cross_slice_criteria": ["fix.ac-1"], "slices": [
            {"id": "one", "title": "one", "contributions": [{"criterion_id": "fix.ac-1", "part": "first"}],
             "write_scope": ["one.txt"], "depends_on": [], "interfaces": [], "targeted_checks": [], "resources": [], "parallel_allowed": False},
            {"id": "two", "title": "two", "contributions": [{"criterion_id": "fix.ac-1", "part": "second"}],
             "write_scope": ["two.txt"], "depends_on": ["one"], "interfaces": [], "targeted_checks": [], "resources": [], "parallel_allowed": False}]}
        worker = {"repo": "worker", "recommendation": "single", "reason": "small scope", "max_parallel": 1,
                  "unknowns": [], "risks": [], "cross_slice_criteria": [], "slices": [{"id": "only"}]}
        self.executable.write_text('#!' + sys.executable + '\nimport json,sys\nprompt=sys.stdin.read()\n'
            'ctx=json.loads(prompt.split("INPUTS_JSON:\\n",1)[1].splitlines()[0])\n'
            'answer=json.dumps(' + repr(api) + ' if ctx["REPO"]=="api" else ' + repr(worker) + ')\n'
            'for e in [{"type":"thread.started","thread_id":"slicer-"+ctx["REPO"]},'
            '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
            '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n')
        run = self.project / "plans/.fix-runs/future-run"
        preparation = planner.context_module.prepare
        def resolver(candidate):
            return candidate_module.resolve(self.project, run, context, candidate, "codex", str(self.executable))
        def advance():
            return preparation.prepare(self.project, run, "fix", context["original_request"], "implement", self.approved_at,
                                       repositories, policy, proposal_path, slicer_resolver=resolver,
                                       require_automatable_checks=True)
        result = advance()
        deadline = time.monotonic() + 90
        while result.get("stage") == "slicer" and result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            time.sleep(.05)
            result = advance()
        self.assertEqual("prepared", result["status"], result)
        workflow = preparation.existing.workflow
        value = workflow.contract(result["contract_path"])
        self.assertTrue(value["initialize_all_repos"])
        self.assertEqual({"api"}, set(value["slice_schedules"]))
        self.assertEqual({"api", "worker"}, set(value["autonomous_slicer_bindings"]))
        setup = slicer.load("autonomous_setup")
        for repo in ("api", "worker"):
            initialized = setup.advance(self.project, run / "contract.json", repo, "codex", str(self.executable), verify_models=False)
            self.assertEqual("initialized", initialized["status"], initialized)
        self.assertFalse(workflow.history(run / "api/slices/one"))

    def test_slice_reconciliation_rejects_source_drift_before_retry(self):
        from test_autonomous_slice_implementation import author_script
        self.test_prepare_rejoins_slicer_and_creates_bound_contract()
        run, _ = self.candidate_bundle()
        contract = run / "contract.json"
        setup, gates = slicer.load("autonomous_setup"), slicer.load("autonomous_gates")
        initialized = setup.advance(self.project, contract, "api", "codex", str(self.executable), verify_models=False)
        self.assertEqual("initialized", initialized["status"], initialized)
        deadline = time.monotonic() + 180
        result = gates.advance(self.project, contract, "api", kind="preflight")
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            time.sleep(.05)
            result = gates.advance(self.project, contract, "api", kind="preflight")
        self.assertEqual("ready", result["status"], result)
        author = slicer.load("autonomous_slice_implementation")
        marker = self.project / "first-unregistered"
        first = ('if not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                 ' pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                 ' (pathlib.Path(task["repo_path"])/"one.txt").write_text("partial\\n")\n'
                 ' for event in [{"type":"thread.started","thread_id":"author-a"},'
                 '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                 '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n'
                 ' sys.exit(0)\n')
        code = author_script().replace("a.txt", "one.txt").replace("part a", "first")
        code = code.replace('call("begin-edit","one.txt")\n', first + 'call("adopt-edit","one.txt")\n', 1)
        self.executable.write_text(code)
        original_start = author.phase.start
        def start_with_drift(*args, **kwargs):
            if "-retry-" in args[2]:
                (self.repo / "one.txt").write_text("unfamiliar concurrent change\n")
            return original_start(*args, **kwargs)
        args = (self.project, contract, "api", "one", "codex", str(self.executable))
        with patch.object(author.phase, "start", side_effect=start_with_drift):
            with self.assertRaises(ValueError):
                result = author.advance(*args)
                while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
                    time.sleep(.05)
                    result = author.advance(*args)
        self.assertEqual("unfamiliar concurrent change\n", (self.repo / "one.txt").read_text())
        self.assertFalse((run / "api/slices/one/state-1.json").exists())

    def test_planner_revision_cannot_remove_explicitly_required_slicing(self):
        runner_spec = importlib.util.spec_from_file_location("ship_test_slicer_runner", HERE / "scripts/ship_run.py")
        runner = importlib.util.module_from_spec(runner_spec)
        runner_spec.loader.exec_module(runner)
        self.planner_proposal["slicing"] = ["api"]
        self.response.write_text(json.dumps(self.planner_proposal))
        previous = copy.deepcopy(self.planner_proposal)
        previous["slicing_required"] = ["api"]
        feedback = {"reason": "schedule needs a correction", "previous_proposal": previous}
        run, _ = self.candidate_bundle()
        args = ["auto-step", "--workflow", "fix", "--run-dir", str(run), "--request", self.context["original_request"],
                "--authorization", "implement", "--approved-at", self.approved_at,
                "--repositories", json.dumps(self.context["repositories"]), "--read-policy", json.dumps(self.context["read_policy"]),
                "--host", "codex", "--executable", str(self.executable), "--proposal-revision", "1",
                "--proposal-feedback", json.dumps(feedback)]
        old = Path.cwd()
        try:
            os.chdir(self.project)
            result = runner.main(args)
            deadline = time.monotonic() + 60
            while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
                time.sleep(.05)
                result = runner.main(args)
        finally:
            os.chdir(old)
        self.assertEqual("revise", result["status"], result)
        self.assertIn("cannot remove explicitly required slicing", result["reason"])
        self.assertEqual(["api"], result["previous_proposal"]["slicing_required"])
        self.assertFalse(run.exists())

    def exercise_detached_bootstrap_slices(self, *, revise=False, reconcile=False, gate_repair=False, gate_reconcile=False):
        from test_autonomous_slice_implementation import combined_host_script
        self.planner_proposal["slicing"] = ["api"]
        if gate_repair:
            self.planner_proposal["contract"]["pre_review_checks"]["api"][0]["argv"] = [sys.executable, "-c",
                "import pathlib,sys; p=pathlib.Path('a.txt'); sys.exit(1 if p.exists() and p.read_text()=='a1\\n' else 0)"]
        if revise:
            self.planner_proposal["slicing_required"] = ["api"]
        self.proposal.update(recommendation="sliced", max_parallel=1, cross_slice_criteria=["fix.ac-1"], slices=[
            {"id": "a", "title": "a", "contributions": [{"criterion_id": "fix.ac-1", "part": "part a"}],
             "write_scope": ["a.txt"], "depends_on": [], "interfaces": [], "targeted_checks": [],
             "resources": [], "parallel_allowed": False},
            {"id": "b", "title": "b", "contributions": [{"criterion_id": "fix.ac-1", "part": "part b"}],
             "write_scope": ["b.txt"], "depends_on": ["a"], "interfaces": [], "targeted_checks": [],
             "resources": [], "parallel_allowed": False}])
        if gate_reconcile:
            self.proposal["slices"][0]["write_scope"] = ["a*"]
        combined = "\n".join(combined_host_script().splitlines()[1:]).replace("prompt=sys.stdin.read()", "prompt=_dispatch_prompt", 1)
        combined = combined.replace('"run_id":"run-1"', '"run_id":"future-run"')
        combined = combined.replace('"data_scope":"null"', '"data_scope":"original case"')
        if gate_reconcile:
            combined = combined.replace('files=[item+".txt"] if item else sorted(source["files"])',
                                        'files=sorted(source["files"])')
        if gate_repair:
            repair = '''if prompt.startswith("Bound slice gate repair inputs"):
 task_path=bound["task_path"]; task=json.loads(pathlib.Path(task_path).read_text())
 evidence=pathlib.Path(task["evidence_dir"]); evidence.mkdir(parents=True,exist_ok=True)
 helper=".agents/workflows/ship-fix/scripts/ship_artifacts.py"
 def call(*args):
  return subprocess.run([sys.executable,"-I","-B",helper,"--task",task_path,*args],capture_output=True,text=True,check=True).stdout.strip()
 call("begin-edit","a.txt"); (pathlib.Path(task["repo_path"])/"a.txt").write_text("a2\\n")
 draft=evidence/"gate-draft.json"; draft.write_text(json.dumps({"task":"repair","decisions":[],"invariants":[],"files":[],"pitfalls":[],"verify":[],"do_not_touch":[],"open_items":[]}))
 call("scope-check"); call("capsule-check",str(draft))
 answer=json.dumps({"status":"done","capsule":str(draft)})
 for event in [{"type":"thread.started","thread_id":"author-a"},{"type":"item.completed","item":{"type":"agent_message","text":answer}},{"type":"turn.completed","usage":{}}]: print(json.dumps(event))
 sys.exit(0)
'''
            if gate_reconcile:
                marker = self.project / "first-gate-unregistered"
                edit = ('  (pathlib.Path(task["repo_path"])/"a-new.txt").unlink()\n' if gate_reconcile == "deleted" else
                        '  (pathlib.Path(task["repo_path"])/"a-new.txt").write_text("partial\\n")\n')
                if gate_reconcile == "completed":
                    first_answer = ('  draft=evidence/"unregistered-draft.json"; draft.write_text("{}")\n'
                                    '  first_answer=json.dumps({"status":"done","capsule":str(draft)})\n')
                else:
                    first_answer = '  first_answer="not json"\n'
                first = (' if not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                         '  pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                         + edit + first_answer +
                         '  for event in [{"type":"thread.started","thread_id":"author-a"},'
                         '{"type":"item.completed","item":{"type":"agent_message","text":first_answer}},'
                         '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n'
                         '  sys.exit(0)\n'
                         ' call("adopt-edit","a-new.txt")\n')
                if gate_reconcile == "unfamiliar":
                    first = first.replace(' call("adopt-edit","a-new.txt")\n',
                        ' answer=json.dumps({"status":"blocked","reason":"unfamiliar user work"})\n'
                        ' for event in [{"type":"thread.started","thread_id":"author-a"},'
                        '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                        '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n'
                        ' sys.exit(0)\n')
                repair = repair.replace(' call("begin-edit","a.txt");', first + ' call("begin-edit","a.txt");', 1)
            combined = combined.replace('if prompt.startswith("Bound slice implementation inputs"):', repair + 'if prompt.startswith("Bound slice implementation inputs"):', 1)
        if reconcile:
            marker = self.project / "first-unregistered-slice"
            if reconcile in {"completed", "mixed"}:
                first_answer = ('  (evidence/"matrix").mkdir(parents=True,exist_ok=True)\n'
                    '  matrix=evidence/"matrix"/"first.json"; matrix.write_text("{}")\n'
                    '  draft=evidence/"first-draft.json"; draft.write_text("{}")\n'
                    '  first_answer=json.dumps({"status":"done","matrix":str(matrix),"capsule":str(draft)})\n')
            else:
                first_answer = '  first_answer="not json"\n'
            if reconcile == "mixed":
                setup = ('marker=pathlib.Path(' + repr(str(marker)) + ')\n'
                         ' count=int(marker.read_text()) if marker.exists() else 0\n'
                         ' if item=="a" and count<2:\n'
                         '  count+=1; marker.write_text(str(count))\n')
                first_answer += '  if count==1: first_answer="not json"\n'
            else:
                setup = ('if item=="a" and not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                         '  pathlib.Path(' + repr(str(marker)) + ').touch()\n')
            edit = ('  (pathlib.Path(task["repo_path"])/filename).unlink()\n' if reconcile == "deleted" else
                    '  (pathlib.Path(task["repo_path"])/filename).write_text("partial\\n")\n')
            replacement = (setup + edit + first_answer +
                '  for event in [{"type":"thread.started","thread_id":"author-a"},'
                '{"type":"item.completed","item":{"type":"agent_message","text":first_answer}},'
                '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n'
                '  sys.exit(0)\n'
                ' if item=="a": call("adopt-edit",filename)\n else: call("begin-edit",filename)')
            if reconcile == "unfamiliar":
                replacement = replacement.replace(' if item=="a": call("adopt-edit",filename)',
                    ' if item=="a":\n'
                    '  blocked=json.dumps({"status":"blocked","reason":"unfamiliar user work"})\n'
                    '  for event in [{"type":"thread.started","thread_id":"author-a"},'
                    '{"type":"item.completed","item":{"type":"agent_message","text":blocked}},'
                    '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n'
                    '  sys.exit(0)')
            combined = combined.replace('call("begin-edit",filename)', replacement, 1)
        combined = combined.replace('{"id":"wiring","status":"not-applicable","reason":"no constructors","sites":[]}',
            '{"id":"security","status":"inspected","reason":"checked","sites":files},'
            '{"id":"coverage","status":"inspected","reason":"checked","sites":files}')
        invalid = copy.deepcopy(self.proposal)
        invalid["slices"][0]["depends_on"] = ["b"]
        slicer_answer = (repr(self.proposal) if not revise else
                         '(' + repr(self.proposal) + ' if "VALIDATION_FEEDBACK_JSON" in _dispatch_prompt else ' + repr(invalid) + ')')
        dispatch = ('#!' + sys.executable + '\nimport json,sys\n_dispatch_prompt=sys.stdin.read()\n'
                    'if _dispatch_prompt.startswith("RESULT_MODE=proposal"):\n'
                    ' answer=json.dumps(' + slicer_answer + ' if "Independently propose a slice schedule" in _dispatch_prompt else '
                    + repr(self.planner_proposal) + ')\n'
                    ' role="slicer-agent" if "Independently propose a slice schedule" in _dispatch_prompt else "planner-agent"\n'
                    ' for event in [{"type":"thread.started","thread_id":role},'
                    '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                    '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n'
                    ' sys.exit(0)\nexec(' + repr(combined) + ')\n')
        self.executable.write_text(dispatch)
        bootstrap = slicer.load("autonomous_bootstrap")
        supervisor = slicer.load("autonomous_supervisor")
        run, _ = self.candidate_bundle()
        self.addCleanup(lambda: supervisor.stop(run / "contract.json") if (run / "contract.json").exists() else None)
        def advance():
            return bootstrap.advance(self.project, "fix", run, self.context["original_request"], "implement",
                self.approved_at, self.context["repositories"], self.context["read_policy"], "codex", str(self.executable))
        result = advance()
        deadline = time.monotonic() + 2400
        while (result["status"] not in {"completed", "blocked"}
               and not (result["status"] == "uncertain" and result.get("recorded_status") == "blocked")
               and time.monotonic() < deadline):
            time.sleep(.2)
            result = advance()
        if reconcile == "unfamiliar" or gate_reconcile == "unfamiliar":
            if result["status"] == "uncertain":
                self.assertTrue(result.get("reconciliation_required"), result)
                self.assertEqual("observe", result.get("next_action"), result)
                result = result["last_result"]
            self.assertEqual("blocked", result["status"], result)
            if reconcile == "unfamiliar":
                self.assertEqual("unfamiliar user work", result["reason"])
                self.assertEqual("partial\n", (self.repo / "a.txt").read_text())
                self.assertFalse((run / "api/slices/a/state-1.json").exists())
            else:
                self.assertEqual("unfamiliar user work", result["reason"])
                self.assertEqual("partial\n", (self.repo / "a-new.txt").read_text())
                self.assertEqual("implemented", json.loads((run / "api/slices/a/state-1.json").read_text())["status"])
            self.assertFalse((run / "completion.json").exists())
            return
        self.assertEqual("completed", result["status"], result)
        self.assertTrue(Path(result["certificate_path"]).is_file())
        workflow = planner.context_module.prepare.existing.workflow
        self.assertEqual("valid", workflow.validate_history(str(run / "contract.json"), "api")["status"])
        if gate_repair:
            self.assertEqual("a2\n", (self.repo / "a.txt").read_text())
            self.assertEqual(1, workflow.validate_history(str(run / "contract.json"), "api")["gate_fix_budget"]["current_used_attempts"])
        if gate_reconcile:
            adoptions = list((run / "api/slices/a/gate-repair").glob("*/evidence/adoptions/*.json"))
            self.assertEqual(1, len(adoptions))
            if gate_reconcile in {"existing", "deleted"}:
                record = json.loads(adoptions[0].read_text())
                self.assertEqual(hashlib.sha256(b"existing user work\n").hexdigest(), record["baseline"]["state"]["sha256"])
            adoptions[0].write_text("{}")
            with self.assertRaises(ValueError):
                workflow.validate_history(str(run / "contract.json"), "api")
        if revise:
            contract = workflow.contract(str(run / "contract.json"))
            self.assertEqual(1, contract["autonomous_slicer_bindings"]["api"]["revision"])
            self.assertEqual(["api"], contract["autonomous_slicing_required"])
        if reconcile:
            decisions = list((run / "api/slices/a/author").glob("*/retry-decision.json"))
            self.assertEqual(2 if reconcile == "mixed" else 1, len(decisions))
            record = json.loads(decisions[0].read_text())
            self.assertEqual(["a.txt"], record["reconciliation"]["unowned_paths"])
            self.assertEqual({"invalid-handoff", "scope-reconciliation"} if reconcile == "mixed" else
                             {"scope-reconciliation" if reconcile == "completed" else "invalid-handoff"},
                             {json.loads(path.read_text())["failure"] for path in decisions})
            adoptions = list((run / "api/slices/a/author").glob("*/evidence/adoptions/*.json"))
            self.assertEqual(1, len(adoptions))
            if reconcile in {"existing", "deleted"}:
                adoption = json.loads(adoptions[0].read_text())
                self.assertEqual(hashlib.sha256(b"existing user work\n").hexdigest(), adoption["baseline"]["state"]["sha256"])
            self.assertEqual("valid", workflow.validate_history(str(run / "contract.json"), "api")["status"])
            adoptions[0].write_text("{}")
            with self.assertRaises(ValueError):
                workflow.validate_history(str(run / "contract.json"), "api")

    def test_detached_bootstrap_slices_and_completes_the_original_request(self):
        self.exercise_detached_bootstrap_slices()

    def test_detached_bootstrap_repairs_failed_slice_checks_and_completes(self):
        self.exercise_detached_bootstrap_slices(gate_repair=True)

    def test_detached_bootstrap_reconciles_unregistered_slice_gate_edit(self):
        self.exercise_detached_bootstrap_slices(gate_repair=True, gate_reconcile=True)

    def test_detached_bootstrap_reconciles_completed_slice_gate_edit(self):
        self.exercise_detached_bootstrap_slices(gate_repair=True, gate_reconcile="completed")

    def test_detached_bootstrap_preserves_existing_file_in_slice_gate_reconciliation(self):
        (self.repo / "a-new.txt").write_text("existing user work\n")
        self.exercise_detached_bootstrap_slices(gate_repair=True, gate_reconcile="existing")

    def test_detached_bootstrap_preserves_deleted_file_in_slice_gate_reconciliation(self):
        (self.repo / "a-new.txt").write_text("existing user work\n")
        self.exercise_detached_bootstrap_slices(gate_repair=True, gate_reconcile="deleted")

    def test_detached_bootstrap_preserves_unfamiliar_slice_gate_edit(self):
        self.exercise_detached_bootstrap_slices(gate_repair=True, gate_reconcile="unfamiliar")

    def test_detached_bootstrap_revises_invalid_slice_schedule_and_completes(self):
        self.exercise_detached_bootstrap_slices(revise=True)

    def test_detached_bootstrap_reconciles_unregistered_partial_slice_work(self):
        self.exercise_detached_bootstrap_slices(reconcile=True)

    def test_detached_bootstrap_reconciles_unregistered_completed_slice_work(self):
        self.exercise_detached_bootstrap_slices(reconcile="completed")

    def test_detached_bootstrap_reconciles_existing_user_file_with_original_baseline(self):
        (self.repo / "a.txt").write_text("existing user work\n")
        self.exercise_detached_bootstrap_slices(reconcile="existing")

    def test_detached_bootstrap_reconciles_deleted_user_file_with_original_baseline(self):
        (self.repo / "a.txt").write_text("existing user work\n")
        self.exercise_detached_bootstrap_slices(reconcile="deleted")

    def test_detached_bootstrap_accounts_technical_and_scope_retries_separately(self):
        self.exercise_detached_bootstrap_slices(reconcile="mixed")

    def test_detached_bootstrap_preserves_unfamiliar_unregistered_work(self):
        self.exercise_detached_bootstrap_slices(reconcile="unfamiliar")

    def test_sliced_bootstrap_preserves_existing_files_outside_initial_scope(self):
        (self.repo / "a.txt").write_text("existing a\n")
        (self.repo / "b.txt").write_text("existing b\n")
        self.exercise_detached_bootstrap_slices()
        run = self.project / "plans/.fix-runs/future-run"
        for name in ("a", "b"):
            state_path = run / "api/slices" / name / "state-1.json"
            state = json.loads(state_path.read_text())
            original = json.loads(Path(state["base_manifest"]).read_text())
            self.assertEqual(hashlib.sha256(("existing " + name + "\n").encode()).hexdigest(),
                             original["files"][name + ".txt"]["sha256"])

    def test_sliced_bootstrap_preserves_git_ignored_user_file(self):
        (self.repo / ".gitignore").write_text("a.txt\nb.txt\n")
        (self.repo / "a.txt").write_text("ignored user work\n")
        for command in (("init",), ("config", "user.name", "Workflow Test"),
                        ("config", "user.email", "workflow@example.invalid"), ("add", "."), ("commit", "-m", "initial")):
            subprocess.run(["git", *command], cwd=self.repo, check=True, capture_output=True)
        self.exercise_detached_bootstrap_slices()
        run = self.project / "plans/.fix-runs/future-run"
        event = json.loads((run / "api/slices/a/state-1.json").read_text())
        original = json.loads(Path(event["base_manifest"]).read_text())
        self.assertEqual(hashlib.sha256(b"ignored user work\n").hexdigest(), original["files"]["a.txt"]["sha256"])
        second = json.loads((run / "api/slices/b/state-1.json").read_text())
        second_base = json.loads(Path(second["base_manifest"]).read_text())
        self.assertEqual({"kind": "missing"}, second_base["files"]["b.txt"])
        first = json.loads((run / "api/state-1.json").read_text())
        proof = Path(first["slice_source_scope_path"])
        record = json.loads(proof.read_text())
        self.assertEqual(["a.txt"], record["additions"])
        self.assertEqual(first["artifact_hashes"][str(proof)], hashlib.sha256(proof.read_bytes()).hexdigest())
        workflow = planner.context_module.prepare.existing.workflow
        value = workflow.contract(str(run / "contract.json"))
        descriptor = json.loads(Path(first["autonomy_scope_descriptor_path"]).read_text())
        initial = json.loads(Path(first["initial_manifest"]).read_text())
        self.assertIn("a.txt", workflow.validate_slice_source_scope(str(run / "contract.json"), value, "api",
                                                                    descriptor, str(proof), initial, current=False))
        with self.assertRaises(ValueError):
            workflow.validate_slice_source_scope(str(run / "contract.json"), value, "api", descriptor, str(proof),
                                                initial, current=True)
        record["additions"] = ["outside.txt"]
        proof.write_text(json.dumps(record))
        with self.assertRaises(ValueError):
            workflow.validate_history(str(run / "contract.json"), "api")

    def test_detached_ship_bootstrap_slices_and_archives_the_approved_plan(self):
        from test_autonomous_slice_implementation import combined_host_script
        plan = self.project / "plans/approved.md"
        plan.parent.mkdir(parents=True, exist_ok=True)
        plan.write_text("# Approved plan\nImplement the scoped behavior.\n")
        self.context = planner.context_module.build(self.project, "ship", "Implement the plan",
            [{"id": "api", "path": str(self.repo)}], {"read_excludes": {}, "inherited_read_policy": None}, plan_path=str(plan))
        self.planner_proposal["source_sha256"] = self.context["source_sha256"]
        self.planner_proposal["slicing"] = ["api"]
        self.planner_proposal["contract"].pop("acceptance")
        self.planner_proposal["contract"]["criteria"][0]["source"] = "approved plan"
        self.proposal.update(recommendation="sliced", max_parallel=1, cross_slice_criteria=["fix.ac-1"], slices=[
            {"id": "a", "title": "a", "contributions": [{"criterion_id": "fix.ac-1", "part": "part a"}],
             "write_scope": ["a.txt"], "depends_on": [], "interfaces": [], "targeted_checks": [],
             "resources": [], "parallel_allowed": False},
            {"id": "b", "title": "b", "contributions": [{"criterion_id": "fix.ac-1", "part": "part b"}],
             "write_scope": ["b.txt"], "depends_on": ["a"], "interfaces": [], "targeted_checks": [],
             "resources": [], "parallel_allowed": False}])
        combined = "\n".join(combined_host_script().splitlines()[1:]).replace("prompt=sys.stdin.read()", "prompt=_dispatch_prompt", 1)
        combined = combined.replace('"run_id":"run-1"', '"run_id":"future-run"')
        combined = combined.replace('"data_scope":"null"', '"data_scope":"original case"')
        combined = combined.replace('{"id":"wiring","status":"not-applicable","reason":"no constructors","sites":[]}',
            '{"id":"security","status":"inspected","reason":"checked","sites":files},'
            '{"id":"coverage","status":"inspected","reason":"checked","sites":files}')
        archive = {"excerpt": "Implement the scoped behavior.", "status": "verified", "criterion_ids": ["fix.ac-1"],
                   "reason": "Accepted with evidence.", "selected": True}
        dispatch = ('#!' + sys.executable + '\nimport json,pathlib,sys\n_dispatch_prompt=sys.stdin.read()\n'
                    'if _dispatch_prompt.startswith("RESULT_MODE=proposal"):\n'
                    ' answer=json.dumps(' + repr(self.proposal) + ' if "Independently propose a slice schedule" in _dispatch_prompt else '
                    + repr(self.planner_proposal) + ')\n role="slicer-agent" if "Independently propose a slice schedule" in _dispatch_prompt else "planner-agent"\n'
                    'elif _dispatch_prompt.startswith("RESULT_MODE=archive-coverage"):\n'
                    ' ctx=json.loads(_dispatch_prompt.split("Inputs (JSON):\\n",1)[1].splitlines()[0])\n'
                    ' answer=json.dumps({"schema_version":2,"plan_sha256":ctx["PLAN_SHA256"],'
                    '"certificate_sha256":ctx["COMPLETION_SHA256"],"whole_plan_inspected":True,'
                    '"selected_scope_inspected":True,"requirements":[' + repr(archive) + ']})\n role="archive-checker"\n'
                    'elif _dispatch_prompt.startswith("RESULT_MODE=archive-index-selection"):\n'
                    ' ctx=json.loads(_dispatch_prompt.split("Inputs (JSON):\\n",1)[1].splitlines()[0])\n'
                    ' inventory=json.loads(pathlib.Path(ctx["INVENTORY_PATH"]).read_text())\n'
                    ' rows=[{"path":item["path"],"before_sha256":item["before_sha256"],'
                    '"decision":"ignore","reason":"not an index"} for item in inventory["documents"]]\n'
                    ' answer=json.dumps({"schema_version":1,"inventory_sha256":ctx["INVENTORY_SHA256"],'
                    '"whole_inventory_inspected":True,"documents":rows})\n role="index-checker"\n'
                    'else:\n exec(' + repr(combined) + ')\n sys.exit(0)\n'
                    'for event in [{"type":"thread.started","thread_id":role},'
                    '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                    '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n')
        self.executable.write_text(dispatch)
        bootstrap, supervisor = slicer.load("autonomous_bootstrap"), slicer.load("autonomous_supervisor")
        run = self.project / "plans/.ship-runs/future-run"
        self.addCleanup(lambda: supervisor.stop(run / "contract.json") if (run / "contract.json").exists() else None)
        def advance():
            return bootstrap.advance(self.project, "ship", run, self.context["original_request"], "implement",
                self.approved_at, self.context["repositories"], self.context["read_policy"], "codex", str(self.executable),
                plan_path=str(plan))
        result = advance()
        deadline = time.monotonic() + 900
        while result["status"] not in {"completed", "blocked"} and time.monotonic() < deadline:
            time.sleep(.2)
            result = advance()
        self.assertEqual("completed", result["status"], result)
        self.assertEqual("archived", result.get("archive_status"))
        self.assertTrue(Path(result["archive_path"]).is_file())
        self.assertFalse(plan.exists())
        self.assertEqual("completed", advance()["status"])

    def test_slicer_rechecks_role_after_waiting_for_repository_lock(self):
        marker = self.project / "slicer-launched"
        self.executable.write_text('#!' + sys.executable + '\nimport pathlib\npathlib.Path(' + repr(str(marker)) + ').touch()\n')
        locks = slicer.journal.repository_locks.paths([str(self.repo)], write=True)
        slicer.journal.repository_locks.directory(create=True)
        fd = os.open(locks[0]["path"], os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        result = self.advance()
        self.assertIn(result["status"], {"running", "uncertain"})
        role = self.project / ".codex/agents/slicer.toml"
        role.write_text(role.read_text() + "\n# changed while waiting\n")
        fcntl.flock(fd, fcntl.LOCK_UN)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            observed = slicer.journal.inspect(Path(result["operation_dir"]), "slicer")
            if observed["status"] == "finished":
                break
            time.sleep(.05)
        self.assertEqual("finished", observed["status"], observed)
        self.assertIn("role", observed["result"].get("error", "").lower())
        self.assertFalse(marker.exists())

    def test_slicer_refuses_changed_plan_after_waiting_for_lock(self):
        plan = self.project / "plan.md"
        plan.write_text("approved plan\n")
        self.context = planner.context_module.build(self.project, "ship", "Implement the plan",
            [{"id": "api", "path": str(self.repo)}], {"read_excludes": {}, "inherited_read_policy": None},
            plan_path=str(plan))
        self.candidate.update(workflow="ship", plan_sha256=self.context["source_sha256"], plan_path=str(plan),
                              approved_snapshot=str(self.project / "future-run/approved-plan.md"))
        marker = self.project / "slicer-launched"
        self.executable.write_text('#!' + sys.executable + '\nimport pathlib\npathlib.Path(' + repr(str(marker)) + ').touch()\n')
        locks = slicer.journal.repository_locks.paths([str(self.repo)], write=True)
        slicer.journal.repository_locks.directory(create=True)
        fd = os.open(locks[0]["path"], os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        result = self.advance()
        plan.write_text("changed plan\n")
        fcntl.flock(fd, fcntl.LOCK_UN)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            observed = slicer.journal.inspect(Path(result["operation_dir"]), "slicer")
            if observed["status"] == "finished":
                break
            time.sleep(.05)
        self.assertEqual("finished", observed["status"], observed)
        self.assertIn("source changed", observed["result"].get("error", "").lower())
        self.assertFalse(marker.exists())


if __name__ == "__main__":
    unittest.main()
