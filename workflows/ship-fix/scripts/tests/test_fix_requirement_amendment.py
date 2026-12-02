"""Regression coverage for requirement additions to an in-progress multi-repo fix."""

import copy
from datetime import datetime, timezone
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

import lifecycle_fixtures as fixtures
from slice_fixtures import SliceLifecycleFixture


workflow = fixtures.workflow
state = fixtures.state
SCRIPT = fixtures.SCRIPT


class LifecycleTestFixture(fixtures.LifecycleFixture, unittest.TestCase):
    pass


class SliceTestFixture(SliceLifecycleFixture, unittest.TestCase):
    pass


class FixRequirementAmendmentTests(unittest.TestCase):
    def setUp(self):
        self.fixture = LifecycleTestFixture()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.run = self.fixture.run
        self.contract = self.fixture.contract
        self.repos = {}
        self.counter = 0
        contract = self.fixture.c
        contract["repos"].append("web")
        web = self.fixture.root / "web-source"
        web.mkdir()
        (web / "source.txt").write_text("before\n")
        contract["repo_paths"]["web"] = str(web)
        web_criterion = copy.deepcopy(contract["criteria"][0])
        web_criterion.update(id="web.local", repos=["web"])
        contract["criteria"].append(web_criterion)
        for group in ("required_gates", "pre_review_checks", "preflight_checks", "required_passes"):
            contract[group]["web"] = copy.deepcopy(contract[group]["api"])
        self.fixture.save("contract.json", contract)
        for repo, root, criterion in (("api", self.fixture.repo, "fix.ac-1"), ("web", web, "web.local")):
            scope = self.fixture.save(f"{repo}-scope.json", ["source.txt"])
            baseline = self.run / repo / "baselines"
            if repo == "web":
                state.baseline(root, baseline, "source.txt")
            self.repos[repo] = {"root": root, "criterion": criterion, "scope": scope, "baseline": str(baseline)}
            self.move(repo, "initialized")
            preflight = self.save(f"{repo}-preflight.json", self.artifact(repo, status="passed",
                                  evidence_paths=[self.evidence(repo, "env.runtime", kind="static")]))
            self.move(repo, "ready", preflight_path=preflight)
            (root / "source.txt").write_text("after\n")
            matrix = self.save(f"{repo}-matrix.json", self.artifact(repo, criteria=[{
                "criterion_id": criterion, "implementation": "source.txt", "assertion": "fixture result",
                "status": "unverified", "reason": "acceptance pending", "evidence_paths": []}]))
            self.move(repo, "implemented", matrix_path=matrix)
            self.move(repo, "pre-review-passed", pre_review_evidence_paths=[self.evidence(repo, "early.tests")])
            current = state.capture(root, ["source.txt"])
            review = self.save(f"{repo}-review.json", self.artifact(repo, round=1,
                source_fingerprint=current["fingerprint"], accepted=True, findings=[], dispositions=[],
                coverage={"read": ["source.txt"], "skipped": [], "mandatory_passes": [
                    {"id": "logic", "status": "inspected", "reason": "checked", "sites": ["source.txt"]},
                    {"id": "wiring", "status": "not-applicable", "reason": "no wiring", "sites": []}]}))
            self.move(repo, "reviewed", review_path=review)
            self.move(repo, "gates-passed", gate_evidence_paths=[self.evidence(repo, "gate.tests")])

    def save(self, name, value):
        return self.fixture.save(name, value)

    def artifact(self, repo, **fields):
        return {"schema_version": 2, "run_id": self.run.name, "repo": repo, **fields}

    def capture(self, repo):
        self.counter += 1
        return self.save(f"{repo}-capture-{self.counter}.json",
                         state.capture(self.repos[repo]["root"], ["source.txt"]))

    def evidence(self, repo, identifier, kind="empirical"):
        source = self.capture(repo)
        log = self.run / f"{repo}-log-{self.counter}.txt"
        log.write_text("fixture check\n")
        record = self.artifact(repo, criterion_id=identifier,
            claims=[{"id": identifier, "assertion": "fixture assertion"}], kind=kind,
            producer="orchestrator", status="passed", command={"early.tests": "targeted tests",
            "gate.tests": "fixture tests"}.get(identifier, "acceptance test"), assertion="inspected",
            scenario="null input", exit_code=0, environment="fixture", data_scope="null",
            before_manifest=source, after_manifest=source, artifact_paths=[str(log)],
            artifact_hashes=workflow.seal_files([source, str(log)]))
        return self.save(f"{repo}-proof-{self.counter}.json", record)

    def move(self, repo, status, **fields):
        item = self.repos[repo]
        events = workflow.history(self.run / repo)
        request = self.save(f"{repo}-request-{self.counter}-{len(events)}.json", {
            "status": status, "source_manifest": self.capture(repo), "scope_path": item["scope"],
            "baseline_dir": item["baseline"], **fields})
        return workflow.transition(self.contract, repo, request, str(self.run / repo / f"state-{len(events)+1}.json"))

    def approval(self):
        states = {}
        for repo in self.repos:
            audit = workflow.validate_history(self.contract, repo)
            states[repo] = {"path": audit["state_path"], "sha256": audit["state_sha256"],
                            "history_sha256": audit["history_sha256"]}
        criterion = copy.deepcopy(self.fixture.c["criteria"][0])
        criterion.update(id="fix.camera", repos=["api", "web"], assessment_repo="web",
                         requirement="Preserve the original on camera failure",
                         verification="Exercise camera failure and assert the original remains")
        return {"schema_version": 2, "run_id": self.run.name, "workflow": "fix",
                "contract_sha256": workflow.sha(self.contract), "previous_amendment_sha256": None,
                "previous_states": states, "approved_by": "user", "decision": "approve",
                "user_question": "Add camera failure?",
                "user_answer": "Yes", "reason": "Original requirement omitted",
                "approved_at": datetime.now(timezone.utc).isoformat(), "criteria": [criterion]}

    def amend(self, approval):
        path = self.save("approval-input.json", approval)
        return subprocess.run(["python3", "-I", "-B", str(SCRIPT), "amend-requirements",
                               "--contract", self.contract, "--file", path], capture_output=True, text=True)

    def verify_repo(self, repo):
        criterion = self.repos[repo]["criterion"]
        assessment = self.save(f"{repo}-assessment.json", self.artifact(repo, producer="checker",
            requirements_match=True, criteria=[{"criterion_id": criterion, "implementation": "met",
            "verification": "verified", "reason": "checked original requirement",
            "evidence_paths": [self.evidence(repo, criterion)]}]))
        self.move(repo, "verified", assessment_path=assessment)

    def test_registration_rejects_foreign_missing_and_tampered_inputs(self):
        approval = self.approval()
        mutations = []
        foreign = copy.deepcopy(approval)
        foreign["run_id"] = "another-run"
        mutations.append(foreign)
        missing = copy.deepcopy(approval)
        missing.pop("user_answer")
        mutations.append(missing)
        rejected = copy.deepcopy(approval)
        rejected["decision"] = "reject"
        mutations.append(rejected)
        changed_contract = copy.deepcopy(approval)
        changed_contract["contract_sha256"] = "0" * 64
        mutations.append(changed_contract)
        missing_repo = copy.deepcopy(approval)
        del missing_repo["previous_states"]["web"]
        mutations.append(missing_repo)
        changed_state = copy.deepcopy(approval)
        changed_state["previous_states"]["web"]["sha256"] = "0" * 64
        mutations.append(changed_state)
        changed_history = copy.deepcopy(approval)
        changed_history["previous_states"]["api"]["history_sha256"] = "0" * 64
        mutations.append(changed_history)
        for bad in mutations:
            with self.subTest(approval=bad):
                result = self.amend(bad)
                self.assertNotEqual(0, result.returncode)
                self.assertNotIn("invalid choice", result.stderr)
                self.assertFalse((self.run / "requirement-amendments").exists())

    def test_registration_preserves_history_and_blocks_old_acceptance(self):
        approval = self.approval()
        existing = {path: path.read_bytes() for repo in self.repos for path in (self.run / repo).glob("state-*.json")}
        original_contract = Path(self.contract).read_bytes()
        result = self.amend(approval)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(original_contract, Path(self.contract).read_bytes())
        self.assertEqual(existing, {path: path.read_bytes() for path in existing})
        for repo in self.repos:
            self.assertEqual("valid", workflow.validate_history(self.contract, repo)["status"])
            self.assertEqual(0, workflow.review_budget_status(self.contract, repo)["used_passes"])
        digest = workflow.digest(self.contract, "web")
        self.assertEqual("ok", digest["status"])
        self.assertEqual("pending", digest["checks"]["evidence"])
        self.assertEqual(["fix.camera"], digest["pending_requirements"])
        with self.assertRaises(ValueError):
            workflow.complete(self.contract, str(self.run / "completion.json"))

    def test_registration_publishes_approval_and_preserves_all_existing_states(self):
        approval = self.approval()
        before = {path: path.read_bytes() for repo in self.repos for path in (self.run / repo).glob("state-*.json")}
        result = workflow.register_fix_amendment(self.contract, approval)
        self.assertEqual(result, workflow.register_fix_amendment(self.contract, approval))
        self.assertEqual(before, {path: path.read_bytes() for path in before})
        self.assertEqual(approval, state.load(result["path"]))
        event = state.load(result["state_path"])
        self.assertEqual(result["sha256"], event["artifact_hashes"][result["path"]])
        self.assertEqual(1, len(workflow.fix_amendment_records(self.contract, self.fixture.c)))
        effective = workflow.contract(self.contract)
        self.assertIn("fix.camera", {item["id"] for item in effective["criteria"]})
        prior_record = state.load(self.evidence("web", "web.local"))
        prior_record["claims"] = [{"id": "fix.camera", "assertion": "old assertion"}]
        prior_record["amendment_sha256"] = result["sha256"]
        old_proof = self.save("repackaged-proof.json", prior_record)
        with self.assertRaisesRegex(ValueError, "Requirement execution needs an absolute path"):
            workflow.proof(effective, "web", old_proof, state.checked_manifest(prior_record["after_manifest"]),
                           "fix.camera")
        for repo in self.repos:
            self.assertEqual("valid", workflow.validate_history(self.contract, repo)["status"])
            self.assertEqual(0, workflow.review_budget_status(self.contract, repo)["used_passes"])
        old_state = self.run / "web" / "state-1.json"
        original = old_state.read_bytes()
        try:
            old_state.write_bytes(original + b" ")
            with self.assertRaisesRegex(ValueError, "history prefix changed"):
                workflow.fix_amendment_records(self.contract, self.fixture.c)
            with self.assertRaises(ValueError):
                workflow.validate_history(self.contract, "web")
        finally:
            old_state.write_bytes(original)

    def test_interrupted_registration_can_resume_without_changing_approval(self):
        approval = self.approval()
        write_once = state.write_once
        def interrupted(path, value, **kwargs):
            if Path(path).name.startswith("state-"):
                raise OSError("interrupted before state publication")
            return write_once(path, value, **kwargs)
        with patch.object(state, "write_once", side_effect=interrupted):
            with self.assertRaisesRegex(OSError, "interrupted"):
                workflow.register_fix_amendment(self.contract, approval)
        self.assertEqual([], workflow.fix_amendment_records(self.contract, self.fixture.c))
        orphan = next((self.run / "requirement-amendments").glob("*.json"))
        changed = {**approval, "reason": "A revised user decision"}
        result = workflow.register_fix_amendment(self.contract, changed)
        self.assertEqual(changed, state.load(result["path"]))
        self.assertEqual(approval, state.load(orphan))
        self.assertNotEqual(str(orphan), result["path"])

    def test_registration_rechecks_source_after_approval_publication(self):
        approval = self.approval()
        before = workflow.history(self.run / "api")[-1][1]
        write_once = state.write_once
        def change_source(path, value, **kwargs):
            result = write_once(path, value, **kwargs)
            if Path(path).parent.name == "requirement-amendments":
                (self.repos["web"]["root"] / "source.txt").write_text("changed during registration\n")
            return result
        with patch.object(state, "write_once", side_effect=change_source):
            with self.assertRaises(ValueError):
                workflow.register_fix_amendment(self.contract, approval)
        self.assertEqual(before, workflow.history(self.run / "api")[-1][1])

    def test_multiple_amendments_require_new_ids_and_preserve_chain(self):
        first = workflow.register_fix_amendment(self.contract, self.approval())
        second = self.approval()
        second["previous_amendment_sha256"] = first["sha256"]
        with self.assertRaisesRegex(ValueError, "IDs already exist"):
            workflow.register_fix_amendment(self.contract, second)
        second["criteria"][0]["id"] = "fix.network"
        published = workflow.register_fix_amendment(self.contract, second)
        records = workflow.contract(self.contract)["_fix_amendments"]
        self.assertEqual([first["sha256"], published["sha256"]], [item["sha256"] for item in records])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_new_evidence_requires_a_matching_completed_phase(self):
        result = workflow.register_fix_amendment(self.contract, self.approval())
        root = self.run / "telemetry"
        start_path, end_path = root / "camera-start.json", root / "camera-end.json"
        phase = {"phase_id": "camera", "phase": "gates", "repo": "web", "event": "phase-start",
                 "at": datetime.now(timezone.utc).isoformat()}
        workflow.phase_from_record(self.contract, dict(phase), str(start_path))
        end = {**phase, "event": "phase-end", "status": "passed", "at": datetime.now(timezone.utc).isoformat()}
        workflow.phase_from_record(self.contract, end, str(end_path))
        old = state.load(self.evidence("web", "web.local"))
        old["claims"] = [{"id": "fix.camera", "assertion": "camera failure preserved the original"}]
        old["criterion_id"] = "fix.camera"
        old["amendment_sha256"] = result["sha256"]
        old["phase_start_path"] = str(start_path)
        old["dependency_manifests"] = {"api": self.capture("api")}
        log = self.run / "camera-new-proof.log"
        log.write_text("camera failure exercised after approval\n")
        old["artifact_paths"] = [str(log)]
        with self.assertRaisesRegex(ValueError, "Requirement execution needs an absolute path"):
            workflow.record_evidence_record(self.contract, "web", old, str(self.run / "camera-record.json"))

    def test_amended_requirement_runner_records_actual_execution(self):
        workflow.register_fix_amendment(self.contract, self.approval())
        module_spec = importlib.util.spec_from_file_location("amendment_runner", SCRIPT.with_name("ship_run_checks.py"))
        runner = importlib.util.module_from_spec(module_spec)
        module_spec.loader.exec_module(runner)
        status, result_path = runner.run_amended_requirement(self.contract, "web", "fix.camera",
            [sys.executable, "-c", "print('real requirement check')"], str(self.run / "new-check"), "new-check")
        self.assertEqual("passed", status)
        result = state.load(result_path)
        self.assertEqual(0, result["exit_code"])
        self.assertIn("real requirement check", Path(result["artifact_paths"][0]).read_text())
        end = state.load(self.run / "telemetry/new-check-end.json")
        self.assertEqual(workflow.sha(result_path), end["checkpoint_sha256"])
        self.assertEqual(result["phase_start_sha256"], end["start_sha256"])
        value = workflow.contract(self.contract)
        criterion = workflow.spec(value, "web", "fix.camera")
        proof = {**result, "amended_execution_path": result_path}
        self.assertIn(result_path, workflow.amended_execution_binding(value, "web", proof, criterion))
        request = state.load(Path(result_path).parent / "evidence-input.json")
        old_log = self.run / "old-proof.log"
        old_log.write_text("pre-existing check result\n")
        with self.assertRaisesRegex(ValueError, "execution artifacts differ"):
            workflow.prepare_evidence_record(self.contract, "web",
                {**request, "artifact_paths": [*request["artifact_paths"], str(old_log)]})
        evidence_path = str(self.run / "camera-evidence.json")
        recorded = workflow.record_evidence_record(self.contract, "web", request, evidence_path)
        workflow.proof(value, "web", evidence_path, state.checked_manifest(recorded["after_manifest"]), "fix.camera")
        original_log = Path(result["artifact_paths"][0]).read_bytes()
        try:
            Path(result["artifact_paths"][0]).write_bytes(original_log + b"altered")
            with self.assertRaises(ValueError):
                workflow.amended_execution_binding(value, "web", proof, criterion)
        finally:
            Path(result["artifact_paths"][0]).write_bytes(original_log)
        second_status, second_path = runner.run_amended_requirement(self.contract, "web", "fix.camera",
            [sys.executable, "-c", "print('real requirement check')"], str(self.run / "new-check-2"), "new-check-2")
        second = state.load(second_path)
        self.assertEqual("passed", second_status)
        self.assertEqual(Path(result["artifact_paths"][0]).read_bytes(), Path(second["artifact_paths"][0]).read_bytes())
        self.assertNotEqual(workflow.sha(result_path), workflow.sha(second_path))
        failed, failed_path = runner.run_amended_requirement(self.contract, "web", "fix.camera",
            [sys.executable, "-c", "raise SystemExit(2)"], str(self.run / "failed-check"), "failed-check")
        self.assertEqual("failed", failed)
        self.assertEqual(2, state.load(failed_path)["exit_code"])
        self.assertEqual("failed", state.load(self.run / "telemetry/failed-check-end.json")["status"])
        with self.assertRaises(ValueError):
            runner.run_amended_requirement(self.contract, "web", "fix.camera",
                [sys.executable, "-c", "from pathlib import Path; Path('source.txt').write_text('changed')"],
                str(self.run / "mutating-check"), "mutating-check")
        self.assertEqual("blocked", state.load(self.run / "telemetry/mutating-check-end.json")["status"])

    def test_requirement_check_phase_cannot_be_forged_via_public_helper(self):
        workflow.register_fix_amendment(self.contract, self.approval())
        output = str(self.run / "telemetry/forged-start.json")
        common = ["python3", "-I", "-B", str(SCRIPT), "phase", "--contract", self.contract, "--out", output]
        flags = subprocess.run(common + ["--phase-id", "forged", "--phase", "requirement-check",
                                        "--event", "phase-start", "--repo", "web"], capture_output=True, text=True)
        self.assertNotEqual(0, flags.returncode)
        self.assertIn("must run through the runner", flags.stderr)
        request = self.save("forged-phase.json", {"phase": "requirement-check", "phase_id": "forged",
                                                   "repo": "web", "event": "phase-start"})
        file_result = subprocess.run(common + ["--file", request], capture_output=True, text=True)
        self.assertNotEqual(0, file_result.returncode)
        self.assertIn("must run through the runner", file_result.stderr)
        self.assertFalse(Path(output).exists())

    def test_empirical_runner_cli_to_recorded_evidence(self):
        registered = self.amend(self.approval())
        self.assertEqual(0, registered.returncode, registered.stderr)
        argv_path = self.save("argv.json", [sys.executable, "-c", "print('independent check')"])
        command = ["python3", "-I", "-B", str(SCRIPT.with_name("ship_run_checks.py")), "amendment-evidence",
                   "--contract", self.contract, "--repo", "web", "--criterion", "fix.camera",
                   "--phase-id", "cli-check", "--out-dir", str(self.run / "cli-check"), "--argv-json", argv_path]
        completed = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(0, completed.returncode, completed.stderr)
        output = json.loads(completed.stdout)
        evidence_path = str(self.run / "cli-evidence.json")
        saved = subprocess.run(["python3", "-I", "-B", str(SCRIPT), "record-evidence", "--contract", self.contract,
                                "--repo", "web", "--from-file", output["evidence_input_path"], "--out", evidence_path],
                               capture_output=True, text=True)
        self.assertEqual(0, saved.returncode, saved.stderr)
        value = workflow.contract(self.contract)
        record = state.load(evidence_path)
        workflow.proof(value, "web", evidence_path, state.checked_manifest(record["after_manifest"]), "fix.camera")
        self.verify_repo("api")
        criterion = workflow.spec(value, "web", "fix.camera")
        self.assertTrue(workflow.amended_execution_binding(value, "web", record, criterion, historical=True))
        with self.assertRaisesRegex(ValueError, "Cross-repo state is stale"):
            workflow.proof(value, "web", evidence_path, state.checked_manifest(record["after_manifest"]), "fix.camera")

    def test_amended_cross_repo_run_completes_with_fresh_checker_acceptance(self):
        registered = self.amend(self.approval())
        self.assertEqual(0, registered.returncode, registered.stderr)
        amendment = json.JSONDecoder().raw_decode(registered.stdout)[0]
        self.verify_repo("api")
        module_spec = importlib.util.spec_from_file_location("completion_runner", SCRIPT.with_name("ship_run_checks.py"))
        runner = importlib.util.module_from_spec(module_spec)
        module_spec.loader.exec_module(runner)
        status, result_path = runner.run_amended_requirement(self.contract, "web", "fix.camera",
            [sys.executable, "-c", "print('camera regression passed')"], str(self.run / "final-check"), "final-check")
        self.assertEqual("passed", status)
        evidence_path = str(self.run / "final-camera-evidence.json")
        workflow.record_evidence(self.contract, "web", str(Path(result_path).parent / "evidence-input.json"), evidence_path)
        local_proof = self.evidence("web", "web.local")
        phase = {"phase_id": "final-checker", "phase": "checker", "repo": "web", "event": "phase-start",
                 "at": datetime.now(timezone.utc).isoformat()}
        workflow.phase_from_record(self.contract, {**phase, "checker_evidence_paths": [local_proof, evidence_path]},
                                   str(self.run / "telemetry/final-checker-start.json"))
        assessment = self.artifact("web", producer="checker", requirements_match=True, checker_phase_id="final-checker",
            fix_requirement_amendment_sha256s=[amendment["sha256"]], criteria=[
                {"criterion_id": identifier, "implementation": "met", "verification": "verified",
                 "reason": "observed and verified", "evidence_paths": [proof]}
                for identifier, proof in (("web.local", local_proof), ("fix.camera", evidence_path))])
        assessment_path = self.save("final-assessment.json", assessment)
        workflow.phase_from_record(self.contract, {**phase, "event": "phase-end", "status": "passed",
            "agent_id": "checker-1", "checkpoint_path": assessment_path, "at": datetime.now(timezone.utc).isoformat()},
            str(self.run / "telemetry/final-checker-end.json"))
        original_evidence = Path(evidence_path).read_bytes()
        Path(evidence_path).write_bytes(original_evidence + b" ")
        with self.assertRaisesRegex(ValueError, "did not inspect"):
            workflow.assessment(workflow.contract(self.contract), "web", assessment_path,
                                state.checked_manifest(state.load(evidence_path)["after_manifest"]))
        Path(evidence_path).write_bytes(original_evidence)
        self.move("web", "verified", assessment_path=assessment_path)
        workflow.complete(self.contract, str(self.run / "completion.json"))
        self.assertEqual("completed", state.load(self.run / "completion.json")["status"])

    def test_amended_dependency_checks_full_source_scope_and_current_state(self):
        workflow.register_fix_amendment(self.contract, self.approval())
        value = workflow.contract(self.contract)
        criterion = next(item for item in value["criteria"] if item["id"] == "fix.camera")
        dependency = self.capture("api")
        state_path = workflow.history(self.run / "api")[-1][1]
        binding = {"state_path": str(state_path), "state_sha256": workflow.sha(state_path),
                   "manifest_sha256": workflow.sha(dependency)}
        record = {"dependency_manifests": {"api": dependency}, "dependency_state_bindings": {"api": binding}}
        self.assertIn(dependency, workflow.amended_dependency_bindings(value, "web", record, criterion))
        generated = {"dependency_manifests": {"api": dependency}}
        workflow.bind_amended_dependencies(value, "web", generated, criterion)
        self.assertEqual(binding, generated["dependency_state_bindings"]["api"])
        with self.assertRaisesRegex(ValueError, "generated by the helper"):
            workflow.bind_amended_dependencies(value, "web", generated, criterion)
        with self.assertRaisesRegex(ValueError, "Missing cross-repo"):
            workflow.amended_dependency_bindings(value, "web", {}, criterion)
        partial = self.save("partial-api.json", state.capture(self.repos["api"]["root"], ["missing.txt"]))
        with self.assertRaisesRegex(ValueError, "source states differ"):
            workflow.amended_dependency_bindings(value, "web", {"dependency_manifests": {"api": partial},
                "dependency_state_bindings": {"api": {**binding, "manifest_sha256": workflow.sha(partial)}}}, criterion)
        Path(dependency).write_text(Path(dependency).read_text() + " ")
        with self.assertRaisesRegex(ValueError, "manifest changed"):
            workflow.amended_dependency_bindings(value, "web", record, criterion)
        binding["manifest_sha256"] = workflow.sha(dependency)
        self.assertIn(dependency, workflow.amended_dependency_bindings(value, "web", record, criterion, historical=True))
        (self.repos["api"]["root"] / "source.txt").write_text("changed after approval\n")
        with self.assertRaisesRegex(ValueError, "source states differ"):
            workflow.amended_dependency_bindings(value, "web", record, criterion)

    def test_amended_assessment_requires_checker_and_all_amendment_hashes(self):
        published = workflow.register_fix_amendment(self.contract, self.approval())
        value = workflow.contract(self.contract)
        final = state.checked_manifest(self.capture("web"))
        assessment = self.artifact("web", producer="orchestrator", requirements_match=True, criteria=[])
        path = self.save("new-assessment.json", assessment)
        with self.assertRaisesRegex(ValueError, "independent checker"):
            workflow.assessment(value, "web", path, final)
        assessment["producer"] = "checker"
        self.save("new-assessment.json", assessment)
        with self.assertRaisesRegex(ValueError, "all applicable requirement amendments"):
            workflow.assessment(value, "web", path, final)
        assessment["fix_requirement_amendment_sha256s"] = [published["sha256"]]
        self.save("new-assessment.json", assessment)
        with self.assertRaisesRegex(ValueError, "checker phase"):
            workflow.assessment(value, "web", path, final)
        assessment["checker_phase_id"] = "checker-added"
        self.save("new-assessment.json", assessment)
        phase = {"phase_id": "checker-added", "phase": "checker", "repo": "web", "event": "phase-start",
                 "at": datetime.now(timezone.utc).isoformat()}
        workflow.phase_from_record(self.contract, dict(phase), str(self.run / "telemetry/checker-added-start.json"))
        end = {**phase, "event": "phase-end", "status": "passed", "agent_id": "checker-1",
               "checkpoint_path": path, "at": datetime.now(timezone.utc).isoformat()}
        workflow.phase_from_record(self.contract, end, str(self.run / "telemetry/checker-added-end.json"))
        with self.assertRaisesRegex(ValueError, "Missing acceptance assessment"):
            workflow.assessment(value, "web", path, final)
        Path(path).write_text(Path(path).read_text() + " ")
        with self.assertRaisesRegex(ValueError, "Checker phase does not bind"):
            workflow.assessment(value, "web", path, final)

    def test_static_added_requirement_uses_independent_checker_inspection(self):
        approval = self.approval()
        approval["criteria"][0].update(id="fix.changelog", kind="static", repos=["web"],
                                       requirement="Document the change", verification="Inspect the release notes")
        approval["criteria"][0].pop("assessment_repo")
        registered = workflow.register_fix_amendment(self.contract, approval)
        source = self.capture("web")
        phase = {"phase_id": "static-check", "phase": "checker", "repo": "web", "event": "phase-start",
                 "at": datetime.now(timezone.utc).isoformat()}
        workflow.phase_from_record(self.contract, dict(phase), str(self.run / "telemetry/static-check-start.json"))
        observation = self.run / "static-observation.txt"
        observation.write_text("Release notes inspected at the recorded source version")
        inspection = self.artifact("web", claims=[{"id": "fix.changelog", "assertion": "release notes describe change"}],
            kind="static", producer="checker", status="passed", assertion="release notes describe change",
            environment="fixture", data_scope="null", before_manifest=source, after_manifest=source,
            artifact_paths=[str(observation)], amendment_sha256=registered["sha256"],
            checker_phase_id="static-check", sites=["CHANGELOG.md"])
        inspection_path = self.save("static-inspection.json", inspection)
        workflow.phase_from_record(self.contract, {**phase, "event": "phase-end", "status": "passed",
            "agent_id": "checker-1", "checkpoint_path": inspection_path, "at": datetime.now(timezone.utc).isoformat()},
            str(self.run / "telemetry/static-check-end.json"))
        request = {**inspection, "checker_inspection_path": inspection_path}
        evidence_path = str(self.run / "static-evidence.json")
        recorded = workflow.record_evidence_record(self.contract, "web", request, evidence_path)
        value = workflow.contract(self.contract)
        workflow.proof(value, "web", evidence_path, state.checked_manifest(recorded["after_manifest"]), "fix.changelog")
        original_history = workflow.history
        def with_author(directory, *args, **kwargs):
            events = original_history(directory, *args, **kwargs)
            return [(sequence, path, {**event, "original_agent_id": "checker-1"}) for sequence, path, event in events]
        with patch.object(workflow, "history", side_effect=with_author):
            with self.assertRaisesRegex(ValueError, "independent of every implementation author"):
                workflow.proof(value, "web", evidence_path, state.checked_manifest(recorded["after_manifest"]),
                               "fix.changelog")
        original_inspection = Path(inspection_path).read_text()
        Path(inspection_path).write_text(original_inspection + " ")
        with self.assertRaisesRegex(ValueError, "does not bind the inspection"):
            workflow.proof(value, "web", evidence_path, state.checked_manifest(recorded["after_manifest"]), "fix.changelog")
        Path(inspection_path).write_text(original_inspection)
        self.verify_repo("api")
        local_proof = self.evidence("web", "web.local")
        acceptance_phase = {"phase_id": "static-acceptance", "phase": "checker", "repo": "web",
                            "event": "phase-start", "at": datetime.now(timezone.utc).isoformat()}
        workflow.phase_from_record(self.contract, {**acceptance_phase, "checker_evidence_paths": [local_proof, evidence_path]},
                                   str(self.run / "telemetry/static-acceptance-start.json"))
        assessment = self.artifact("web", producer="checker", requirements_match=True,
            checker_phase_id="static-acceptance", fix_requirement_amendment_sha256s=[registered["sha256"]], criteria=[
                {"criterion_id": identifier, "implementation": "met", "verification": "verified",
                 "reason": "inspected and verified", "evidence_paths": [proof]}
                for identifier, proof in (("web.local", local_proof), ("fix.changelog", evidence_path))])
        assessment_path = self.save("static-assessment.json", assessment)
        workflow.phase_from_record(self.contract, {**acceptance_phase, "event": "phase-end", "status": "passed",
            "agent_id": "checker-2", "checkpoint_path": assessment_path, "at": datetime.now(timezone.utc).isoformat()},
            str(self.run / "telemetry/static-acceptance-end.json"))
        self.move("web", "verified", assessment_path=assessment_path)
        workflow.complete(self.contract, str(self.run / "completion.json"))
        self.assertEqual("completed", state.load(self.run / "completion.json")["status"])

    def test_previously_verified_repos_cannot_complete_without_new_assessment(self):
        for repo in self.repos:
            self.verify_repo(repo)
        approval = self.approval()
        result = self.amend(approval)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("verified", workflow.history(self.run / "web")[-1][2]["status"])
        with self.assertRaises(ValueError):
            workflow.complete(self.contract, str(self.run / "completion.json"))
        self.assertFalse((self.run / "completion.json").exists())

    def test_exhausted_budget_cannot_be_reset_by_amendment(self):
        for round_number in range(2, 5):
            self.move("api", "edited-unverified", action="plan-gap")
            self.move("api", "pre-review-passed", matrix_path=str(self.run / "api-matrix.json"),
                      pre_review_evidence_paths=[self.evidence("api", "early.tests")])
            source = state.capture(self.repos["api"]["root"], ["source.txt"])
            review = self.save(f"api-review-{round_number}.json", self.artifact("api", round=round_number,
                source_fingerprint=source["fingerprint"], accepted=True, findings=[], dispositions=[],
                coverage={"read": ["source.txt"], "skipped": [], "mandatory_passes": [
                    {"id": "logic", "status": "inspected", "reason": "checked", "sites": ["source.txt"]},
                    {"id": "wiring", "status": "not-applicable", "reason": "no wiring", "sites": []}]}))
            self.move("api", "reviewed", review_path=review)
            self.move("api", "gates-passed", gate_evidence_paths=[self.evidence("api", "gate.tests")])
        before = workflow.review_budget_status(self.contract, "api")
        self.assertEqual((3, 3), (before["used_passes"], before["limit"]))
        approval = self.approval()
        result = self.amend(approval)
        self.assertEqual(0, result.returncode, result.stderr)
        after = workflow.review_budget_status(self.contract, "api")
        self.assertEqual((before["used_passes"], before["limit"]), (after["used_passes"], after["limit"]))
        with self.assertRaises(ValueError):
            self.move("api", "edited-unverified", action="plan-gap")

    def test_capped_run_grants_plan_gap_for_added_criterion(self):
        for round_number in range(2, 5):
            self.move("api", "edited-unverified", action="plan-gap")
            self.move("api", "pre-review-passed", matrix_path=str(self.run / "api-matrix.json"),
                      pre_review_evidence_paths=[self.evidence("api", "early.tests")])
            source = state.capture(self.repos["api"]["root"], ["source.txt"])
            review = self.save(f"api-capped-review-{round_number}.json", self.artifact("api", round=round_number,
                source_fingerprint=source["fingerprint"], accepted=True, findings=[], dispositions=[],
                coverage={"read": ["source.txt"], "skipped": [], "mandatory_passes": [
                    {"id": "logic", "status": "inspected", "reason": "checked", "sites": ["source.txt"]},
                    {"id": "wiring", "status": "not-applicable", "reason": "no wiring", "sites": []}]}))
            self.move("api", "reviewed", review_path=review)
            self.move("api", "gates-passed", gate_evidence_paths=[self.evidence("api", "gate.tests")])
        self.move("api", "capped", reason="budget exhausted")
        registered = workflow.register_fix_amendment(self.contract, self.approval())
        latest = workflow.history(self.run / "api")[-1][2]
        review = latest["review_path"]
        grant = self.save("grant-added-criterion.json", self.artifact("api", workflow="fix",
            contract_sha256=workflow.sha(self.contract), additional_passes=1, purpose="plan-gap",
            reason="Complete new requirement", approved_by="user", user_authorization="Grant one pass",
            approval_question="Grant one pass?", approved_at=datetime.now(timezone.utc).isoformat(),
            previous_state_path=registered["state_path"], previous_state_sha256=workflow.sha(registered["state_path"]),
            review_path=review, review_sha256=workflow.sha(review), review_round=4,
            finding_ids=[], criterion_ids=["fix.camera"]))
        granted = self.move("api", "gates-passed", budget_grant_path=grant)
        self.assertEqual(4, granted["review_fix_limit"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        self.assertEqual(3, workflow.review_budget_status(self.contract, "api")["used_passes"])

    def test_cross_repo_grant_uses_registration_time(self):
        for round_number in range(2, 5):
            self.move("web", "edited-unverified", action="plan-gap")
            self.move("web", "pre-review-passed",
                      pre_review_evidence_paths=[self.evidence("web", "early.tests")])
            source = state.capture(self.repos["web"]["root"], ["source.txt"])
            review = self.save(f"web-grant-review-{round_number}.json", self.artifact(
                "web", round=round_number, source_fingerprint=source["fingerprint"],
                accepted=True, findings=[], dispositions=[], coverage={
                    "read": ["source.txt"], "skipped": [], "mandatory_passes": [
                        {"id": "logic", "status": "inspected", "reason": "checked", "sites": ["source.txt"]},
                        {"id": "wiring", "status": "not-applicable", "reason": "no wiring", "sites": []}]}))
            self.move("web", "reviewed", review_path=review)
            self.move("web", "gates-passed", gate_evidence_paths=[self.evidence("web", "gate.tests")])
        self.move("web", "capped", reason="budget exhausted")
        events = workflow.history(self.run / "web")
        predecessor = events[-1][1]
        grant = self.artifact("web", workflow="fix", contract_sha256=workflow.sha(self.contract),
            additional_passes=2, purpose="plan-gap", reason="Complete new requirement", approved_by="user",
            user_authorization="Grant two passes", approval_question="Grant two passes?",
            approved_at=datetime.now(timezone.utc).isoformat(), previous_state_path=str(predecessor),
            previous_state_sha256=workflow.sha(predecessor), review_path=review,
            review_sha256=workflow.sha(review), review_round=4, finding_ids=[], criterion_ids=["fix.camera"])
        grant_path = self.save("cross-repo-grant.json", grant)
        with self.assertRaises(ValueError):
            self.move("web", "gates-passed", budget_grant_path=grant_path)
        registered = workflow.register_fix_amendment(self.contract, self.approval())
        registration = state.load(registered["state_path"])
        self.assertLess(state.timestamp(events[-1][2]["at"]), state.timestamp(registration["at"]))
        for changes in (
            {"approved_at": events[-1][2]["at"]},
            {"criterion_ids": ["fix.ac-1"]},
            {"contract_sha256": "0" * 64},
            {"previous_state_sha256": "0" * 64},
            {"approved_by": "other"},
        ):
            with self.subTest(changes=changes):
                bad = self.save("bad-cross-repo-grant.json", {**grant, **changes})
                with self.assertRaises(ValueError):
                    self.move("web", "gates-passed", budget_grant_path=bad)
                self.assertEqual(len(events), len(workflow.history(self.run / "web")))
        grant["approved_at"] = datetime.now(timezone.utc).isoformat()
        grant_path = self.save("cross-repo-grant.json", grant)
        before = {path: path.read_bytes() for repo in self.repos
                  for path in (self.run / repo).glob("state-*.json")}
        before[Path(grant_path)] = Path(grant_path).read_bytes()
        before[Path(registered["path"])] = Path(registered["path"]).read_bytes()
        request = self.save("cross-repo-request.json", {
            "status": "gates-passed", "source_manifest": self.capture("web"),
            "budget_grant_path": grant_path})
        target = self.run / "web" / f"state-{len(events) + 1}.json"
        with patch.object(state, "write_once") as publish:
            prospective = workflow.transition(self.contract, "web", request, str(target))
        self.assertEqual(5, prospective["review_fix_limit"])
        publish.assert_called_once()
        self.assertFalse(target.exists())
        # Reproduce a state published by the earlier transition implementation.
        with patch.object(workflow, "validate_history"):
            result = self.move("web", "gates-passed", budget_grant_path=grant_path)
        self.assertEqual((3, 5, 4), (result["review_fix_count"], result["review_fix_limit"],
                                     result["latest_review_round"]))
        self.assertEqual("valid", workflow.validate_history(self.contract, "web")["status"])
        workflow.contract(self.contract)
        for command, arguments in (("validate-history", ["--repo", "web"]), ("validate-contract", [])):
            result = subprocess.run(["python3", "-I", "-B", str(SCRIPT), command,
                                     "--contract", self.contract, *arguments], capture_output=True, text=True)
            self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(before, {path: path.read_bytes() for path in before})

    def test_old_check_cannot_be_repackaged_after_registration(self):
        old = state.load(self.evidence("web", "web.local"))
        approval = self.approval()
        result = self.amend(approval)
        self.assertEqual(0, result.returncode, result.stderr)
        amendment = next((self.run / "requirement-amendments").glob("*.json"))
        old["claims"] = [{"id": "fix.camera", "assertion": "camera failure preserved the old data"}]
        old["criterion_id"] = "fix.camera"
        old["amendment_sha256"] = workflow.sha(amendment)
        old["dependency_manifests"] = {"api": self.capture("api")}
        request = self.save("repackaged-old-evidence.json", old)
        result = subprocess.run(["python3", "-I", "-B", str(SCRIPT), "record-evidence", "--contract",
                                 self.contract, "--repo", "web", "--from-file", request,
                                 "--out", str(self.run / "repackaged-record.json")], capture_output=True, text=True)
        self.assertNotEqual(0, result.returncode, result.stdout)
        self.assertFalse((self.run / "repackaged-record.json").exists())

    def test_registered_amendment_and_preceding_states_are_immutable(self):
        approval = self.approval()
        result = self.amend(approval)
        self.assertEqual(0, result.returncode, result.stderr)
        amendment = next((self.run / "requirement-amendments").glob("*.json"))
        for path in (Path(self.contract), Path(approval["previous_states"]["api"]["path"]), amendment):
            with self.subTest(path=path):
                original = path.read_bytes()
                try:
                    path.write_bytes(original + b" ")
                    with self.assertRaises((ValueError, OSError)):
                        workflow.validate_history(self.contract, "api")
                finally:
                    path.write_bytes(original)


class SlicedFixRequirementAmendmentTests(unittest.TestCase):
    """An addition after accepted slices must retain the sealed schedule and finish."""

    save = FixRequirementAmendmentTests.save
    artifact = FixRequirementAmendmentTests.artifact
    capture = FixRequirementAmendmentTests.capture
    evidence = FixRequirementAmendmentTests.evidence
    move = FixRequirementAmendmentTests.move
    amend = FixRequirementAmendmentTests.amend

    def setUp(self):
        self.fixture = SliceTestFixture()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.run = self.fixture.run
        self.contract = self.fixture.contract
        self.counter = 0
        web = self.fixture.root / "web-source"
        web.mkdir()
        (web / "source.txt").write_text("before\n")
        contract = self.fixture.c
        contract["repos"].append("web")
        contract["repo_paths"]["web"] = str(web)
        web_criterion = copy.deepcopy(contract["criteria"][0])
        web_criterion.update(id="web.local", repos=["web"])
        contract["criteria"].append(web_criterion)
        for group in ("required_gates", "pre_review_checks", "preflight_checks", "required_passes"):
            contract[group]["web"] = copy.deepcopy(contract[group]["api"])
        self.fixture.save("contract.json", contract)
        baseline = self.run / "web/baselines"
        state.baseline(web, baseline, "source.txt")
        self.repos = {"web": {"root": web, "criterion": "web.local",
                              "scope": self.save("web-scope.json", ["source.txt"]), "baseline": str(baseline)}}

    def phase(self, repo, identifier, event, **fields):
        record = {"phase_id": identifier, "phase": "checker", "event": event, "repo": repo,
                  "at": datetime.now(timezone.utc).isoformat(), **fields}
        out = self.run / "telemetry" / f"{identifier}-{'start' if event == 'phase-start' else 'end'}.json"
        workflow.phase_from_record(self.contract, record, str(out))
        return str(out)

    def test_accepted_slices_and_multi_repo_amendment_reach_completion(self):
        f = self.fixture

        def api_move(status, **fields):
            events = workflow.history(self.run / "api")
            f.counter += 1
            request = f.save(f"api-whole-request-{f.counter}.json", {
                "status": status, "source_manifest": f.cap(["a.txt", "b.txt"]),
                "scope_path": f.repo_scope, "baseline_dir": str(f.base), **fields})
            return workflow.transition(self.contract, "api", request,
                                       str(self.run / "api" / f"state-{len(events)+1}.json"))

        api_move("initialized")
        pre = f.save("api-preflight.json", f.artifact(status="passed", evidence_paths=[
            f.evidence("env.runtime", "static", source=f.cap(["a.txt", "b.txt"]))]))
        api_move("ready", preflight_path=pre)
        f.accept("a", "a.txt")
        f.accept("b", "b.txt")
        slice_states = {path: path.read_bytes() for path in (self.run / "api/slices").rglob("state-*.json")}
        gate = f.gate("whole-slice-gate.json")
        matrix = f.save("whole-matrix.json", f.artifact(criteria=[{"criterion_id": "fix.ac-1",
            "implementation": "slices a and b", "assertion": "whole criterion", "status": "unverified",
            "reason": "independent acceptance pending", "evidence_paths": []}]))
        api_move("implemented", matrix_path=matrix, slice_gate_path=gate,
                 slice_authors={"a": "author-a", "b": "author-b"})
        api_move("pre-review-passed", matrix_path=matrix, slice_gate_path=gate,
                 pre_review_evidence_paths=[f.evidence("early.tests", source=f.cap(["a.txt", "b.txt"]))])
        api_move("reviewed", review_path=f.slice_review("whole", ["a.txt", "b.txt"], 1))
        api_move("gates-passed", gate_evidence_paths=[f.evidence("gate.tests", source=f.cap(["a.txt", "b.txt"]))])

        self.move("web", "initialized")
        pre = self.save("web-preflight.json", self.artifact("web", status="passed",
                        evidence_paths=[self.evidence("web", "env.runtime", kind="static")]))
        self.move("web", "ready", preflight_path=pre)
        (self.repos["web"]["root"] / "source.txt").write_text("after\n")
        web_matrix = self.save("web-matrix.json", self.artifact("web", criteria=[{"criterion_id": "web.local",
            "implementation": "source.txt", "assertion": "local assertion", "status": "unverified",
            "reason": "acceptance pending", "evidence_paths": []}]))
        self.move("web", "implemented", matrix_path=web_matrix)
        self.move("web", "pre-review-passed", pre_review_evidence_paths=[self.evidence("web", "early.tests")])
        source = state.capture(self.repos["web"]["root"], ["source.txt"])
        web_review = self.save("web-review.json", self.artifact("web", round=1,
            source_fingerprint=source["fingerprint"], accepted=True, findings=[], dispositions=[],
            coverage={"read": ["source.txt"], "skipped": [], "mandatory_passes": [
                {"id": "logic", "status": "inspected", "reason": "checked", "sites": ["source.txt"]},
                {"id": "wiring", "status": "not-applicable", "reason": "no wiring", "sites": []}]}))
        self.move("web", "reviewed", review_path=web_review)
        self.move("web", "gates-passed", gate_evidence_paths=[self.evidence("web", "gate.tests")])

        anchors = {}
        for repo in ("api", "web"):
            audit = workflow.validate_history(self.contract, repo)
            anchors[repo] = {"path": audit["state_path"], "sha256": audit["state_sha256"],
                             "history_sha256": audit["history_sha256"]}
        criterion = {**f.c["criteria"][0], "id": "fix.documentation", "kind": "static", "repos": ["api", "web"],
                     "assessment_repo": "web", "requirement": "Document the behavior across repositories",
                     "verification": "Inspect the change record"}
        approval = {"schema_version": 2, "run_id": self.run.name, "workflow": "fix",
                    "contract_sha256": workflow.sha(self.contract), "previous_amendment_sha256": None,
                    "previous_states": anchors, "approved_by": "user", "decision": "approve",
                    "user_question": "Add the omitted requirement?", "user_answer": "Yes",
                    "reason": "Original brief omitted it", "approved_at": datetime.now(timezone.utc).isoformat(),
                    "criteria": [criterion]}
        result = self.amend(approval)
        self.assertEqual(0, result.returncode, result.stderr)
        amendment = next((self.run / "requirement-amendments").glob("*.json"))
        amendment_hash = workflow.sha(amendment)
        self.assertEqual(slice_states, {path: path.read_bytes() for path in slice_states})
        workflow.checked_slice_schedule(workflow.contract(self.contract), "api", f.schedule)

        api_evidence = f.evidence("fix.ac-1", source=f.cap(["a.txt", "b.txt"]))
        api_assessment = f.save("api-assessment.json", f.artifact(producer="checker", requirements_match=True,
            criteria=[{"criterion_id": "fix.ac-1", "implementation": "met", "verification": "verified",
                       "reason": "original scenario checked", "evidence_paths": [api_evidence]}]))
        api_move("verified", assessment_path=api_assessment)
        web_original = self.evidence("web", "web.local")
        manifest = self.capture("web")
        log = self.run / "checker-inspection.txt"
        log.write_text("Documentation inspected\n")
        api_manifest = workflow.history(self.run / "api")[-1][2]["source_manifest"]
        inspection = self.artifact("web", claims=[{"id": "fix.documentation", "assertion": "documented"}],
            kind="static", producer="checker", status="passed", assertion="documented", environment="fixture",
            data_scope="null", before_manifest=manifest, after_manifest=manifest, artifact_paths=[str(log)],
            dependency_manifests={"api": api_manifest}, amendment_sha256=amendment_hash,
            checker_phase_id="inspection", sites=["source.txt"])
        self.phase("web", "inspection", "phase-start")
        inspection_path = self.save("checker-inspection.json", inspection)
        self.phase("web", "inspection", "phase-end", status="passed", agent_id="checker-1",
                   checkpoint_path=inspection_path)
        proof = {**inspection, "checker_inspection_path": inspection_path}
        proof_path = str(self.run / "added-proof.json")
        workflow.record_evidence_record(self.contract, "web", proof, proof_path)
        self.phase("web", "assessment", "phase-start", checker_evidence_paths=[web_original, proof_path])
        rows = [{"criterion_id": identifier, "implementation": "met", "verification": "verified",
                 "reason": "independently checked", "evidence_paths": [path]} for identifier, path in
                (("web.local", web_original), ("fix.documentation", proof_path))]
        assessment = self.save("web-assessment.json", self.artifact("web", producer="checker",
            requirements_match=True, criteria=rows, checker_phase_id="assessment",
            fix_requirement_amendment_sha256s=[amendment_hash]))
        self.phase("web", "assessment", "phase-end", status="passed", agent_id="checker-1",
                   checkpoint_path=assessment)
        self.move("web", "verified", assessment_path=assessment)
        workflow.complete(self.contract, str(self.run / "completion.json"))
        self.assertEqual("completed", state.load(self.run / "completion.json")["status"])
        self.assertEqual(slice_states, {path: path.read_bytes() for path in slice_states})


if __name__ == "__main__":
    unittest.main()
