"""Shared isolated lifecycle fixtures for scheduler integration and scenario tests."""

from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import signal
import shutil
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch

from lifecycle_fixtures import LifecycleFixture
from lifecycle_context import workflow
from test_autonomous_implementation import author_script
from test_autonomous_repair import repair_script
from autonomous_gate_repair_fixtures import gate_repair_script


HERE = Path(__file__).resolve().parents[2] / "lib"
spec = importlib.util.spec_from_file_location("test_autonomous_schedule", HERE / "autonomous_schedule.py")
schedule = importlib.util.module_from_spec(spec)
spec.loader.exec_module(schedule)
spec = importlib.util.spec_from_file_location("test_autonomous_supervisor", HERE / "autonomous_supervisor.py")
supervisor = importlib.util.module_from_spec(spec)
spec.loader.exec_module(supervisor)
spec = importlib.util.spec_from_file_location("test_autonomous_planner", HERE / "autonomous_planner.py")
planner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(planner)
spec = importlib.util.spec_from_file_location("test_autonomous_bootstrap", HERE / "autonomous_bootstrap.py")
bootstrap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bootstrap)
spec = importlib.util.spec_from_file_location("test_schedule_archive_coverage", HERE / "archive_coverage.py")
archive_coverage = importlib.util.module_from_spec(spec)
spec.loader.exec_module(archive_coverage)
spec = importlib.util.spec_from_file_location("test_schedule_archive_review", HERE / "autonomous_archive_review.py")
archive_review = importlib.util.module_from_spec(spec)
spec.loader.exec_module(archive_review)
spec = importlib.util.spec_from_file_location("test_schedule_archive_transaction", HERE / "archive_transaction.py")
archive_transaction = importlib.util.module_from_spec(spec)
spec.loader.exec_module(archive_transaction)
spec = importlib.util.spec_from_file_location("test_schedule_archive_evidence", HERE / "archive_evidence.py")
archive_evidence = importlib.util.module_from_spec(spec)
spec.loader.exec_module(archive_evidence)
spec = importlib.util.spec_from_file_location("test_schedule_archive_guard", HERE / "archive_certificate_guard.py")
archive_guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(archive_guard)


class AutonomousScheduleFixture(LifecycleFixture):
    def setUp(self):
        super().setUp()
        self.root = self.root.resolve()
        self.run = self.run.resolve()
        self.contract = str(Path(self.contract).resolve())
        self.project = self.root / "project"
        (self.project / ".agents/workflows").mkdir(parents=True)
        (self.project / ".agents/workflows/ship-fix").symlink_to(HERE.parent, target_is_directory=True)
        source = HERE.parents[2]
        shutil.copytree(source / "roles", self.project / ".agents/roles")
        shutil.copytree(source / "platforms", self.project / ".agents/platforms")
        shutil.copy(source / "install/templates/agent-models.yaml", self.project / ".agents/agent-models.yaml")
        sync = subprocess.run([sys.executable, "-I", "-B", schedule.review.MODELS, "sync", "--host", "codex"],
                              cwd=self.project, capture_output=True, text=True)
        self.assertEqual(0, sync.returncode, sync.stderr)
        self.executable = self.project / "codex"
        self.response = self.project / "response.json"
        self.executable.write_text('#!' + sys.executable + '\n'
            'import json,pathlib,sys\nsys.stdin.read()\nanswer=pathlib.Path(' + repr(str(self.response)) + ').read_text()\n'
            'for e in [{"type":"thread.started","thread_id":"reviewer-id"},'
            '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
            '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n')
        self.executable.chmod(0o755)
        self.now = datetime.now(timezone.utc)
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": (self.now - timedelta(minutes=1)).isoformat(),
                              "review_fix_limit": 8, "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 1, "deadline_seconds": 86400}
        self.c["telemetry_policy"] = {"repair_phase_required": True, "agent_review_required": True}
        self.c["required_gates"]["api"][0].pop("command")
        self.c["required_gates"]["api"][0]["argv"] = [sys.executable, "-I", "-B", "-c", "print('gate passed')"]
        self.save("contract.json", self.c)
        self.meta = {"schema_version": 2, "run_id": self.run.name, "workflow": "fix", "repos": ["api"],
                     "started_at": (self.now - timedelta(seconds=1)).isoformat(),
                     "description": "Fix the original scenario"}
        self.save("run.json", self.meta)

    def step(self, **kwargs):
        return schedule.step(self.project, self.contract, "codex", str(self.executable), **kwargs)

    def controller_recovery_fixture(self, limit):
        self.c["autonomy"]["technical_retries"] = limit
        self.save("contract.json", self.c)
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        lock_path, control_path = directory / "supervisor.lock", directory / "supervisor-control.lock"
        lock_path.touch()
        control_path.touch()
        control_path.chmod(0o600)
        lock = os.open(lock_path, os.O_RDWR)
        self.addCleanup(os.close, lock)
        config = {"contract_path": self.contract, "contract_sha256": workflow.sha(self.contract),
                  "project_root": str(self.project), "host": "codex", "executable": str(self.executable),
                  "control_device": control_path.stat().st_dev, "control_inode": control_path.stat().st_ino}
        supervisor.journal.publish(directory / "supervisor-config.json", config)
        return directory, config, lock

    def exercise_ship_archive_coverage(self, *, pending, mutate_index=True, gate_index=False, other_run=False):
        run = self.project / "plans/.ship-runs/archive-coverage"
        plan = self.project / "plans/approved.md"
        plan.parent.mkdir(parents=True, exist_ok=True)
        if other_run:
            other_state = plan.parent / ".fix-runs/other/state.json"
            other_state.parent.mkdir(parents=True, exist_ok=True)
            other_state.write_text("initial state")
        plan.write_text("# Approved plan\nImplement the scoped behavior. [design](guide.md)\n"
                        + ("Migrate the remaining data.\n" if pending else ""))
        if not pending:
            (self.project / "README.md").write_text("[approved plan](plans/approved.md#section)\n")
            (self.project / "notes.md").write_text("Example filename: `approved.md`\n")
        check = lambda identifier: {"id": identifier, "kind": "empirical", "verification": "command passes",
                                    "argv": [sys.executable, "-I", "-B", "-c", "print('passed')"]}
        proposal = {"schema_version": 1, "source_sha256": hashlib.sha256(plan.read_bytes()).hexdigest(),
            "contract": {"criteria": [{"id": "ac-1", "mandatory": True, "repos": ["api"], "kind": "static",
                "requirement": "Implement the scoped behavior", "source": "approved plan", "verification": "inspect source",
                "environment": "fixture", "data_scope": "null"}], "required_gates": {"api": [check("gate.tests")]},
                "pre_review_checks": {"api": [check("early.tests")]}, "preflight_checks": {"api": [check("env.tests")]},
                "prerequisites": [], "cross_repo_contracts": [], "budget_work_items": {"api": "archive-coverage"}},
            "scopes": {"api": {"scope": ["source.txt"], "source_scope": ["source.txt"], "excludes": []}}}
        body = json.loads(Path(self.review()).read_text())
        body["coverage"]["mandatory_passes"] = [{"id": name, "status": "inspected", "reason": "checked",
                                                   "sites": ["source.txt"]} for name in ("logic", "security", "coverage")]
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        checked = {"assessment": {"requirements_match": True, "criteria": [{"criterion_id": "ac-1",
            "implementation": "met", "verification": "verified", "reason": "inspected source",
            "evidence_paths": ["evidence:inspection-1"]}]}, "static_evidence": [{"id": "inspection-1",
            "criterion_id": "ac-1", "assertion": "correct source", "sites": ["source.txt"],
            "environment": "fixture", "data_scope": "null"}]}
        archive_rows = [{"excerpt": "Implement the scoped behavior.", "status": "verified",
                         "criterion_ids": ["ac-1"], "reason": "Accepted with evidence.", "selected": True}]
        if pending:
            archive_rows.append({"excerpt": "Migrate the remaining data.", "status": "pending",
                                 "criterion_ids": [], "reason": "Outside this run.", "selected": False})
        legacy_rows = [{key: value for key, value in row.items() if key != "selected"} for row in archive_rows]
        dispatch = ('\nif prompt.startswith("RESULT_MODE=proposal"):\n'
                    '    answer=' + repr(json.dumps(proposal)) + '\n    role="planner-id"\n'
                    'elif prompt.startswith("RESULT_MODE=archive-coverage"):\n'
                    '    ctx=json.loads(prompt.split("Inputs (JSON):\\n",1)[1].splitlines()[0])\n'
                    '    answer=json.dumps({"schema_version":2,"plan_sha256":ctx["PLAN_SHA256"],'
                    '"certificate_sha256":ctx["COMPLETION_SHA256"],"whole_plan_inspected":True,"selected_scope_inspected":True,'
                    '"requirements":' + repr(archive_rows) + '})\n'
                    '    if "-retry-" not in prompt:\n'
                    '        answer=' + ('json.dumps({"schema_version":1,"plan_sha256":ctx["PLAN_SHA256"],'
                        '"certificate_sha256":ctx["COMPLETION_SHA256"],"whole_plan_inspected":True,'
                        '"requirements":' + repr(legacy_rows) + '})' if pending else repr("invalid json")) + '\n'
                    '    role="archive-checker-id"\n'
                    'elif prompt.startswith("RESULT_MODE=archive-index-selection"):\n'
                    + (('    import time\n    marker=pathlib.Path(' + repr(str(run / "index-checking")) + ')\n'
                        '    release=pathlib.Path(' + repr(str(run / "index-release")) + ')\n'
                        '    marker.touch()\n    while not release.exists(): time.sleep(.02)\n') if gate_index else '') +
                    '    import time\n'
                    '    if "-retry-" not in prompt: time.sleep(2)\n'
                    '    ctx=json.loads(prompt.split("Inputs (JSON):\\n",1)[1].splitlines()[0])\n'
                    '    inventory=json.loads(pathlib.Path(ctx["INVENTORY_PATH"]).read_text())\n'
                    '    rows=[{"path":item["path"],"before_sha256":item["before_sha256"],'
                    '"decision":"update" if pathlib.Path(item["path"]).name=="README.md" else "ignore",'
                    '"reason":"Index link" if pathlib.Path(item["path"]).name=="README.md" else "Code example"}'
                    ' for item in inventory["documents"]]\n'
                    '    answer=json.dumps({"schema_version":1,"inventory_sha256":ctx["INVENTORY_SHA256"],'
                    '"whole_inventory_inspected":True,"documents":rows})\n    role="index-checker-id"\n'
                    'elif prompt.startswith("Bound assessment inputs"):\n'
                    '    answer=json.dumps(' + repr(checked) + ')\n    role="checker-id"\n'
                    'elif prompt.startswith("Bound review inputs"):\n'
                    '    ctx=json.loads(prompt.splitlines()[1]); state=json.loads(pathlib.Path(ctx["state_path"]).read_text())\n'
                    '    review=json.loads(pathlib.Path(' + repr(str(self.response)) + ').read_text())\n'
                    '    review["review"]["source_fingerprint"]=state["source_fingerprint"]\n'
                    '    answer=json.dumps(review)\n    role="reviewer-id"\n'
                    'else:\n    role=None\n'
                    'if role:\n'
                    '    for e in [{"type":"thread.started","thread_id":role},'
                    '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                    '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                    '    sys.exit(0)\n')
        writer = author_script().replace('"criterion_id":"fix.ac-1"', '"criterion_id":"ac-1"')
        self.executable.write_text(writer.replace("prompt = sys.stdin.read()\n", "prompt = sys.stdin.read()\n" + dispatch))
        args = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py", "auto",
                "--workflow", "ship", "--run-dir", str(run), "--plan-path", str(plan), "--request", "Implement the first requirement",
                "--authorization", "Run autonomously", "--approved-at", (self.now - timedelta(minutes=1)).isoformat(),
                "--repositories", json.dumps([{"id": "api", "path": str(self.repo)}]),
                "--read-policy", json.dumps({"read_excludes": {}, "inherited_read_policy": None}),
                "--host", "codex", "--executable", str(self.executable)]
        result = subprocess.run(args, cwd=self.project, capture_output=True, text=True, timeout=30)
        self.assertEqual(0, result.returncode, result.stderr)
        contract = str(run / "contract.json")
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline and not (run / "operations/supervisor-config.json").exists():
            time.sleep(.05)
        self.assertTrue((run / "operations/supervisor-config.json").exists(), "controller was not started")
        self.addCleanup(supervisor.stop, contract)
        deadline = time.monotonic() + 480
        changed_index = False
        changed_other = False
        while time.monotonic() < deadline:
            outcome = supervisor.status(contract)
            if other_run and not changed_other and list((run / "api").glob("state-*.json")):
                other_state.write_text("updated by another run")
                changed_other = True
            if (mutate_index and not pending and not changed_index
                    and list((run / "operations").glob("auto-index-review-*-task.json"))):
                with (self.project / "README.md").open("a") as handle:
                    handle.write("Concurrent edit.\n")
                changed_index = True
                if gate_index:
                    marker = run / "index-checking"
                    until = time.monotonic() + 60
                    while not marker.exists() and time.monotonic() < until:
                        time.sleep(.02)
                    self.assertTrue(marker.exists())
                    with patch.object(schedule.archive_review, "scope_status", return_value={"status": "completed"}):
                        interim = schedule.completion_status(Path(contract), workflow.contract(contract))
                    self.assertEqual(("blocked", "archive"), (interim.get("status"), interim.get("stage")), interim)
                    (run / "index-release").touch()
            if outcome["status"] in {"blocked", "completed"}:
                break
            time.sleep(.05)
        if not pending:
            self.assertEqual(mutate_index, changed_index)
            if other_run:
                self.assertTrue(changed_other)
            if outcome.get("status") == "blocked" and self.repo == self.project:
                value = workflow.contract(contract)
                event = workflow.history(run / "api")[-1][2]
                observation = json.loads(Path(event["non_git_observation_path"]).read_text())["source"]
                current = workflow.capture_non_git_inventory(value, "api")
                differences = sorted(name for name in set(observation["files"]) | set(current["files"])
                                     if observation["files"].get(name) != current["files"].get(name))
                outcome["inventory_differences"] = differences
            self.assertEqual(("completed", "archived"), (outcome.get("status"), outcome.get("archive_status")), outcome)
            self.assertFalse(plan.exists())
            archived = Path(outcome["archive_path"])
            self.assertEqual(self.project / "plans/done/approved.md", archived)
            self.assertIn("[design](../guide.md)", archived.read_text())
            self.assertEqual("[approved plan](plans/done/approved.md#section)\n" + ("Concurrent edit.\n" if mutate_index else ""),
                             (self.project / "README.md").read_text())
            self.assertEqual("Example filename: `approved.md`\n", (self.project / "notes.md").read_text())
            receipt = json.loads(Path(outcome["publication_path"]).read_text())
            intent = json.loads(Path(receipt["transaction_path"]).read_text())
            selected = json.loads(Path(intent["selection_path"]).read_text())
            self.assertEqual([str(self.project / "README.md")], selected["result"]["update_paths"])
            self.assertEqual([str(self.project / "notes.md")], selected["result"]["ignored_paths"])
            if mutate_index:
                self.assertTrue(selected["phase_id"].endswith("-retry-1"))
                self.assertEqual(1, selected["technical_retries_used"])
                prior_index_id = selected["phase_id"].removesuffix("-retry-1")
                self.assertIn(str(run / "telemetry" / (prior_index_id + "-end.json")), selected["artifact_hashes"])
            value = workflow.contract(contract)
            self.assertEqual("archived", value["_archive"]["status"])
            def verify():
                return archive_evidence.verify_artifacts(contract, value, intent["preparation_path"],
                                                         intent["inventory_path"], intent["selection_path"])
            self.assertEqual("ready", verify()["status"])
            selection_path = Path(intent["selection_path"])
            selection_bytes = selection_path.read_bytes()
            selection_path.write_bytes(selection_bytes + b" ")
            try:
                with self.assertRaises(ValueError):
                    verify()
            finally:
                selection_path.write_bytes(selection_bytes)
            transcript = run / "operations" / (selected["phase_id"] + "-stdout")
            transcript_bytes = transcript.read_bytes()
            transcript.write_bytes(transcript_bytes + b"tampered")
            try:
                with self.assertRaises(ValueError):
                    verify()
            finally:
                transcript.write_bytes(transcript_bytes)
            with patch.object(archive_evidence.links_v1, "rebase", return_value="forged"):
                with self.assertRaisesRegex(ValueError, "preview differs"):
                    verify()
            publication = Path(outcome["publication_path"])
            publication_bytes = publication.read_bytes()
            ready = json.loads((run / "archive/publication-ready.json").read_text())
            temporary = Path(ready["temporary_path"])
            self.assertTrue(temporary.exists())
            self.assertTrue(os.path.samefile(archived, temporary))
            publication.unlink()
            recovering = workflow.contract(contract)
            self.assertEqual("recovery-required", recovering["_archive"]["status"])
            resumed = schedule.archive_publication.advance(self.project, Path(contract), recovering,
                                                            verify_completion=schedule.completion_status)
            self.assertEqual("archived", resumed["archive_status"])
            self.assertEqual(publication_bytes, publication.read_bytes())
            self.assertTrue(temporary.exists())
            status_command = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py",
                              "status", "--contract", contract]
            checked = subprocess.run(status_command, cwd=self.project, capture_output=True, text=True, timeout=90)
            self.assertEqual(0, checked.returncode, checked.stderr)
            self.assertEqual("archived", json.loads(checked.stdout)["archive_status"])
            automatic_status = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py",
                                "auto-status", "--bootstrap-dir", json.loads(result.stdout)["bootstrap_dir"],
                                "--repositories", args[args.index("--repositories") + 1],
                                "--read-policy", args[args.index("--read-policy") + 1]]
            checked_auto = subprocess.run(automatic_status, cwd=self.project, capture_output=True, text=True, timeout=90)
            self.assertEqual(0, checked_auto.returncode, checked_auto.stderr)
            self.assertEqual("archived", json.loads(checked_auto.stdout)["archive_status"])
            rejoined = subprocess.run(args, cwd=self.project, capture_output=True, text=True, timeout=90)
            self.assertEqual(0, rejoined.returncode, rejoined.stderr)
            self.assertEqual(("completed", "archived"), (json.loads(rejoined.stdout)["status"],
                                                          json.loads(rejoined.stdout)["archive_status"]))
            self.assertFalse(plan.exists())
            alternate = list(args)
            alternate_run = self.project / "plans/.ship-runs/alternate-name"
            alternate[alternate.index("--run-dir") + 1] = str(alternate_run)
            rejoined_other_name = subprocess.run(alternate, cwd=self.project, capture_output=True, text=True, timeout=90)
            self.assertEqual(0, rejoined_other_name.returncode, rejoined_other_name.stderr)
            self.assertEqual(contract, json.loads(rejoined_other_name.stdout)["contract_path"])
            self.assertFalse(alternate_run.exists())
            index_path = self.project / "README.md"
            index_bytes = index_path.read_bytes()
            index_path.write_bytes(index_bytes + b"later edit\n")
            try:
                updated_index = subprocess.run(status_command, cwd=self.project, capture_output=True, text=True, timeout=90)
                self.assertEqual(0, updated_index.returncode, updated_index.stderr)
                self.assertEqual("archived", json.loads(updated_index.stdout)["archive_status"])
            finally:
                index_path.write_bytes(index_bytes)
            archived_bytes = archived.read_bytes()
            archived.write_bytes(archived_bytes + b"tampered")
            try:
                stale = subprocess.run(status_command, cwd=self.project, capture_output=True, text=True, timeout=90)
                self.assertEqual(0, stale.returncode, stale.stderr)
                stale_status = json.loads(stale.stdout)
                self.assertEqual("uncertain", stale_status["status"], stale_status)
                self.assertTrue(stale_status["reconciliation_required"])
                self.assertIn("Published archive changed", stale_status["reason"])
                stale_auto = subprocess.run(automatic_status, cwd=self.project, capture_output=True, text=True, timeout=90)
                self.assertEqual(0, stale_auto.returncode, stale_auto.stderr)
                stale_auto_status = json.loads(stale_auto.stdout)
                self.assertEqual("uncertain", stale_auto_status["status"], stale_auto_status)
                self.assertTrue(stale_auto_status["reconciliation_required"])
                self.assertIn("Published archive changed", stale_auto_status["reason"])
            finally:
                archived.write_bytes(archived_bytes)
            return
        self.assertEqual(("completed", "not-archived"), (outcome.get("status"), outcome.get("archive_status")), outcome)
        self.assertIn("assessment_path", outcome)
        self.assertEqual(["Migrate the remaining data."] if pending else [], outcome["pending_requirements"])
        certificate = json.loads((run / "completion.json").read_text())
        accepted = archive_coverage.certified_criteria(contract, workflow.contract(contract), certificate, workflow=workflow)
        self.assertEqual(frozenset({"ac-1"}), accepted)
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            reviewed = archive_review.advance(self.project, contract, "codex", str(self.executable), verify_models=False,
                                               verify_completion=schedule.completion_status)
            if reviewed["status"] not in {"running", "uncertain"}:
                break
            time.sleep(.05)
        self.assertEqual(("completed", "not-archived"), (reviewed.get("status"), reviewed.get("archive_status")), reviewed)
        record = json.loads(Path(reviewed["assessment_path"]).read_text())
        self.assertEqual("scope-complete", record["result"]["status"])
        self.assertEqual(["Migrate the remaining data."], record["result"]["pending_requirements"])
        self.assertTrue(record["phase_id"].endswith("-retry-1"))
        prior = record["phase_id"].removesuffix("-retry-1")
        self.assertIn(str(run / "telemetry" / (prior + "-end.json")), record["artifact_hashes"])
        self.assertTrue(plan.is_file())
        self.assertEqual("not-archived", reviewed["archive_status"])
        self.assertEqual("completed", schedule.completion_status(Path(contract), workflow.contract(contract))["status"])
        with patch.object(schedule.archive_review, "scope_status", return_value=None):
            awaiting = schedule.completion_status(Path(contract), workflow.contract(contract))
        self.assertEqual(("blocked", "archive"), (awaiting["status"], awaiting["stage"]))
        self.assertEqual("Whole-plan coverage review and archival are pending", awaiting["reason"])
        pointer = run / "archive/scope-completion.json"
        pointer_bytes = pointer.read_bytes()
        altered = json.loads(pointer_bytes)
        altered["report_sha256"] = "0" * 64
        pointer.write_text(json.dumps(altered))
        try:
            with self.assertRaises(ValueError):
                schedule.completion_status(Path(contract), workflow.contract(contract))
        finally:
            pointer.write_bytes(pointer_bytes)
        metadata_path = run / "run.json"
        metadata_bytes = metadata_path.read_bytes()
        changed_metadata = json.loads(metadata_bytes)
        changed_metadata["description"] = "Implement the whole plan"
        metadata_path.write_text(json.dumps(changed_metadata))
        try:
            with self.assertRaises(ValueError):
                schedule.completion_status(Path(contract), workflow.contract(contract))
        finally:
            metadata_path.write_bytes(metadata_bytes)
        status_command = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py",
                          "status", "--contract", contract]
        checked_status = subprocess.run(status_command, cwd=self.project, capture_output=True, text=True, timeout=60)
        self.assertEqual(0, checked_status.returncode, checked_status.stderr)
        self.assertEqual("completed", json.loads(checked_status.stdout)["status"])
        automatic_status = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py",
                            "auto-status", "--bootstrap-dir", json.loads(result.stdout)["bootstrap_dir"],
                            "--repositories", args[args.index("--repositories") + 1],
                            "--read-policy", args[args.index("--read-policy") + 1]]
        checked_auto = subprocess.run(automatic_status, cwd=self.project, capture_output=True, text=True, timeout=60)
        self.assertEqual(0, checked_auto.returncode, checked_auto.stderr)
        self.assertEqual("completed", json.loads(checked_auto.stdout)["status"])
        self.source.write_text("changed after certification\n")
        try:
            for command in (status_command, automatic_status):
                stale_status = subprocess.run(command, cwd=self.project, capture_output=True, text=True, timeout=60)
                if stale_status.returncode == 0:
                    observed = json.loads(stale_status.stdout)
                    self.assertEqual("uncertain", observed.get("status"), observed)
                    self.assertTrue(observed.get("reconciliation_required"), observed)
                    self.assertRegex(observed.get("reason", ""), "(?i)(source|input|changed|stale)")
                else:
                    self.assertRegex(json.loads(stale_status.stderr).get("reason", ""), "(?i)(source|input|changed|stale)")
        finally:
            self.source.write_text("after\n")
        self.assertEqual(["ac-1"], record["verified_criteria"])
        self.assertEqual(reviewed, archive_review.advance(self.project, contract, "codex", str(self.executable),
                                                          verify_models=False, verify_completion=schedule.completion_status))

    def bootstrap_recovery_fixture(self):
        run = self.project / "plans/.fix-runs/bootstrap-recovery"
        policy = {"read_excludes": {}, "inherited_read_policy": None}
        repositories = [{"id": "api", "path": str(self.repo)}]
        context = bootstrap.planner.context_module.build(self.project, "fix", "Fix scenario", repositories, policy)
        config = {"schema_version": 1, "workflow": "fix", "run_dir": str(run), "request": "Fix scenario",
                  "authorization": "Run", "approved_at": self.now.isoformat(), "repositories": repositories,
                  "read_policy": policy, "host": "codex", "executable": str(self.executable), "plan_path": None,
                  "project": str(self.project), "context_sha256": bootstrap.state.digest(context)}
        directory = bootstrap.bootstrap_directory(self.project, context, ())
        with bootstrap.state.open_directory(directory, create=True):
            pass
        bootstrap.journal.publish(directory / "bootstrap-config.json", config)
        return run, directory, config

    def exercise_controller_review_repair(self, *, partial):
        self.c["telemetry_policy"].update(agent_implementation_required=True, agent_repair_required=True)
        self.c["author_rotation"] = "capsule"
        self.c["pre_review_checks"]["api"][0].pop("command")
        self.c["pre_review_checks"]["api"][0]["argv"] = [sys.executable, "-I", "-B", "-c", "print('early passed')"]
        self.save("contract.json", self.c)
        self.ready()
        finding = {"id": "api-1", "file": "source.txt", "line": 1, "severity": "Warning", "status": "new",
                   "category": "Logic", "description": "wrong output", "recommendation": "fix result",
                   "failure_scenario": "null returns wrong result", "verification_expectation": "verify result",
                   "criterion_ids": ["fix.ac-1"], "verification_kind": "empirical"}
        body = json.loads(Path(self.review([finding])).read_text())
        self.response.write_text(json.dumps(body))
        repair_code = "\n".join(repair_script("repair-id").splitlines()[1:]).replace(
            "prompt = sys.stdin.read()", "prompt = _dispatch_prompt", 1)
        if getattr(self, "protected_repair", False):
            injection = '(pathlib.Path(task["repo_path"]) / "generated.log").write_text("overwritten\\n")\n'
            repair_code = repair_code.replace('call("begin-edit", "source.txt")\n',
                                              injection + 'call("begin-edit", "source.txt")\n', 1)
        if partial:
            marker = self.project / "first-partial-review-repair"
            first = ('if not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                     ' pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                     ' call("begin-edit", "source.txt")\n'
                     ' (pathlib.Path(task["repo_path"]) / "source.txt").write_text("partial\\n")\n'
                     ' for e in [{"type":"thread.started","thread_id":"first-repair"},'
                     '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                     '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                     ' sys.exit(0)\n'
                     'assert (pathlib.Path(task["repo_path"]) / "source.txt").read_text() == "partial\\n"\n')
            repair_code = repair_code.replace('call("begin-edit", "source.txt")\n', first + 'call("begin-edit", "source.txt")\n', 1)
        dispatcher = ('\nif prompt.startswith("Bound review repair inputs"):\n'
                      '    _dispatch_prompt=prompt\n    exec(' + repr(repair_code) + ')\n    sys.exit(0)\n'
                      'if prompt.startswith("Bound review inputs"):\n'
                      '    context=json.loads(prompt.splitlines()[1])\n'
                      '    previous=json.loads(pathlib.Path(context["state_path"]).read_text())\n'
                      '    body=json.loads(pathlib.Path(' + repr(str(self.response)) + ').read_text())\n'
                      '    if previous.get("latest_review_round",0):\n'
                      '        applied=json.loads(pathlib.Path(previous["applied_path"]).read_text())\n'
                      '        proof=applied["applied"][0]["evidence_paths"][0]\n'
                      '        body["findings"]=[]\n'
                      '        body["dispositions"]=[{"id":"api-1","status":"resolved",'
                      '"reason":"original case verified","evidence_paths":[proof]}]\n'
                      '    answer=json.dumps({"review":body,"static_evidence":[]})\n'
                      '    for e in [{"type":"thread.started","thread_id":"reviewer-id"},'
                      '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                      '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                      '    sys.exit(0)\n')
        self.executable.write_text(author_script().replace("prompt = sys.stdin.read()\n", "prompt = sys.stdin.read()\n" + dispatcher))
        args = (self.project, self.contract, "codex", str(self.executable))
        self.assertEqual("running", supervisor.start(*args)["status"])
        self.addCleanup(supervisor.stop, self.contract)
        deadline = time.monotonic() + getattr(self, "review_repair_timeout", 180)
        outcome = {}
        while time.monotonic() < deadline:
            outcome = supervisor.status(self.contract)
            if outcome["status"] == "blocked":
                break
            time.sleep(.05)
        self.assertEqual("blocked", outcome["status"], outcome)
        if getattr(self, "protected_repair", False):
            self.assertNotEqual("gates-passed", outcome.get("stage"), outcome)
            starts = [json.loads(path.read_text()) for path in (self.run / "telemetry").glob("auto-repair-*-start.json")]
            records = [item["writer_git_source"] for item in starts if item.get("writer_git_source", {}).get("protection")]
            self.assertTrue(records)
            protected = json.loads(Path(records[0]["protection"]["path"]).read_text())
            self.assertEqual("protected user content\n", (Path(protected["baseline_dir"]) / "generated.log").read_text())
            return
        self.assertEqual("gates-passed", outcome.get("stage"), outcome)
        events = workflow.history(self.run / "api")
        self.assertEqual(["needs-fix", "edited-unverified", "pre-review-passed", "reviewed", "gates-passed"],
                         [event[2]["status"] for event in events[-5:]])
        self.assertEqual((1, 2), (events[-1][2]["review_fix_count"], events[-1][2]["latest_review_round"]))
        if partial:
            self.assertIn("-retry-1", events[-4][2]["repair_phase_id"])
        self.assertEqual("fixed\n", self.source.read_text())
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def exercise_auto_completes_verified_fix_after_revising_invalid_proposal(self, adopt=False, reconcile=False):
        original = "Fix the original observable behavior"
        run = self.project / "plans/.fix-runs/from-automatic-input"
        shared_input = self.project / "shared-input.txt"
        shared_input.write_text("original dependency\n")
        command = [sys.executable, "-I", "-B", "-c", getattr(self, "automatic_check_code", "print('check passed')")]
        check = lambda identifier: {"id": identifier, "kind": "empirical", "argv": command,
                                    "verification": "command passes"}
        proposal = {"schema_version": 1, "source_sha256": hashlib.sha256(original.encode()).hexdigest(),
            "contract": {"criteria": [{"id": "fix.ac-1", "mandatory": True, "repos": ["api"], "kind": "static",
                "requirement": "correct behavior", "source": "user request", "verification": "inspect source",
                "environment": "fixture", "data_scope": "null"}], "required_gates": {"api": [check("gate.tests")]},
                "pre_review_checks": {"api": [check("early.tests")]}, "preflight_checks": {"api": [check("env.tests")]},
                "prerequisites": [], "cross_repo_contracts": [], "budget_work_items": {"api": "automatic-verified-fix"},
                "acceptance": {"original_scenario": "null input", "expected_behavior": "correct output",
                               "non_goals": "no unrelated changes", "mode": "improvement", "criterion_ids": ["fix.ac-1"]}},
            "scopes": {"api": {"scope": ["source.txt"], "source_scope": ["source.txt"], "excludes": []}}}
        proposal["contract"]["required_gates"]["api"][0]["input_paths"] = [str(shared_input)]
        proposal["contract"]["deliverables"] = {"api": [{"id": "result", "path": str(self.source.resolve()),
            "criterion_ids": ["fix.ac-1"], "required_at": {"scope": "repo"}}]}
        invalid = json.loads(json.dumps(proposal))
        del invalid["contract"]["criteria"][0]["environment"]
        body = json.loads(Path(self.review()).read_text())
        body["coverage"]["mandatory_passes"] = [{"id": name, "status": "inspected", "reason": "checked",
                                                   "sites": ["source.txt"]} for name in ("logic", "security", "coverage")]
        if adopt or (reconcile and reconcile not in {"technical", "interrupted"}):
            body["coverage"]["read"].append("new-file.txt")
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        checked = {"assessment": {"requirements_match": True, "criteria": [{"criterion_id": "fix.ac-1",
                    "implementation": "met", "verification": "verified", "reason": "inspected source",
                    "evidence_paths": ["evidence:inspection-1"]}]},
                   "static_evidence": [{"id": "inspection-1", "criterion_id": "fix.ac-1",
                       "assertion": "correct behavior is present", "sites": ["source.txt"],
                       "environment": "fixture", "data_scope": "null"}]}
        dispatch = ('\nif prompt.startswith("RESULT_MODE=proposal"):\n'
                    '    answer=' + repr(json.dumps(proposal)) + ' if "VALIDATION_FEEDBACK_JSON:" in prompt else '
                    + repr(json.dumps(invalid)) + '\n'
                    '    role="planner-id"\n'
                    'elif prompt.startswith("Bound assessment inputs"):\n'
                    '    answer=json.dumps(' + repr(checked) + ')\n    role="checker-id"\n'
                    'elif prompt.startswith("Bound review inputs"):\n'
                    '    import hashlib\n    ctx=json.loads(prompt.splitlines()[1])\n'
                    '    state=json.loads(pathlib.Path(ctx["state_path"]).read_text())\n'
                    '    manifest=state["deliverable_manifest_path"]\n'
                    '    review=json.loads(pathlib.Path(' + repr(str(self.response)) + ').read_text())\n'
                    '    review["review"]["deliverable_binding"]={"path":manifest,"sha256":hashlib.sha256(pathlib.Path(manifest).read_bytes()).hexdigest()}\n'
                    '    answer=json.dumps(review)\n    role="reviewer-id"\n'
                    'else:\n    role=None\n'
                    'if role:\n'
                    '    for e in [{"type":"thread.started","thread_id":role},'
                    '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                    '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                    '    sys.exit(0)\n')
        writer = author_script()
        if getattr(self, "overwrite_protected", False):
            marker = self.root / "protected-author-executions"
            injection = ('execution_marker=pathlib.Path(' + repr(str(marker)) + ')\n'
                         'execution_count=int(execution_marker.read_text()) if execution_marker.exists() else 0\n'
                         'execution_marker.write_text(str(execution_count+1))\n'
                         '(pathlib.Path(task["repo_path"]) / "generated.log").write_text("overwritten\\n")\n')
            writer = writer.replace('call("begin-edit", "source.txt")\n', injection + 'call("begin-edit", "source.txt")\n', 1)
        if adopt:
            injection = ('(pathlib.Path(task["repo_path"]) / "new-file.txt").write_text("new content\\n")\n'
                         'try:\n call("scope-check")\n'
                         'except subprocess.CalledProcessError:\n call("adopt-edit", "new-file.txt")\n')
            writer = writer.replace('call("begin-edit", "source.txt")\n',
                                    injection + 'call("begin-edit", "source.txt")\n', 1)
        if reconcile == "mixed":
            marker = getattr(self, "author_marker_dir", self.project) / "first-author-attempt"
            injection = ('marker=pathlib.Path(' + repr(str(marker)) + ')\n'
                         'attempt_count=int(marker.read_text())+1 if marker.exists() else 1\n'
                         'marker.write_text(str(attempt_count))\n'
                         'if attempt_count==1:\n'
                         ' call("begin-edit", "source.txt")\n'
                         ' (pathlib.Path(task["repo_path"]) / "source.txt").write_text("partial\\n")\n'
                         ' for e in [{"type":"thread.started","thread_id":"writer-id"},'
                         '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                         '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                         ' sys.exit(0)\n'
                         'if attempt_count==2:\n'
                         ' (pathlib.Path(task["repo_path"]) / "new-file.txt").write_text("new content\\n")\n'
                         'else:\n call("adopt-edit", "new-file.txt")\n')
            writer = writer.replace('call("begin-edit", "source.txt")\n',
                                    injection + 'call("begin-edit", "source.txt")\n', 1)
            writer = writer.replace('call("scope-check")\n', 'if attempt_count>=3: call("scope-check")\n')
        elif reconcile in {"technical", "interrupted"}:
            marker = getattr(self, "author_marker_dir", self.project) / "first-author-attempt"
            answer = ('json.dumps({"status":"interrupted","reason":"fixture interruption"})'
                      if reconcile == "interrupted" else '"not json"')
            injection = ('if not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                         ' pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                         ' call("begin-edit", "source.txt")\n'
                         ' (pathlib.Path(task["repo_path"]) / "source.txt").write_text("partial\\n")\n'
                         ' for e in [{"type":"thread.started","thread_id":"writer-id"},'
                         '{"type":"item.completed","item":{"type":"agent_message","text":' + answer + '}},'
                         '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                         ' sys.exit(0)\n')
            writer = writer.replace('call("begin-edit", "source.txt")\n',
                                    injection + 'call("begin-edit", "source.txt")\n', 1)
        elif reconcile:
            marker = getattr(self, "author_marker_dir", self.project) / "first-author-attempt"
            injection = ('first_attempt = not pathlib.Path(' + repr(str(marker)) + ').exists()\n'
                         'if first_attempt:\n'
                         ' pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                         + (' (pathlib.Path(task["repo_path"]) / "new-file.txt").unlink()\n' if reconcile == "deleted" else
                            ' (pathlib.Path(task["repo_path"]) / "new-file.txt").write_text("new content\\n")\n') +
                         'else:\n call("adopt-edit", "new-file.txt")\n')
            writer = writer.replace('call("begin-edit", "source.txt")\n',
                                    injection + 'call("begin-edit", "source.txt")\n', 1)
            writer = writer.replace('call("scope-check")\n', 'if not first_attempt: call("scope-check")\n')
        self.executable.write_text(writer.replace("prompt = sys.stdin.read()\n", "prompt = sys.stdin.read()\n" + dispatch))
        args = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py", "auto",
                "--workflow", "fix", "--run-dir", str(run), "--request", original,
                "--authorization", "Run the approved scope autonomously",
                "--approved-at", (self.now - timedelta(minutes=1)).isoformat(),
                "--repositories", json.dumps([{"id": "api", "path": str(self.repo)}]),
                "--read-policy", json.dumps({"read_excludes": {}, "inherited_read_policy": None}),
                "--host", "codex", "--executable", str(self.executable)]
        started = subprocess.run(args, cwd=self.project, capture_output=True, text=True, timeout=30)
        self.assertEqual(0, started.returncode, started.stderr)
        self.assertEqual("running", json.loads(started.stdout)["status"])
        contract = str(run / "contract.json")
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline and not (run / "operations/supervisor-config.json").exists():
            time.sleep(.05)
        self.assertTrue((run / "operations/supervisor-config.json").exists(), "controller was not started")
        self.addCleanup(supervisor.stop, contract)
        deadline = time.monotonic() + 480
        outcome = {}
        while time.monotonic() < deadline:
            outcome = supervisor.status(contract)
            if (outcome["status"] in {"blocked", "completed"} or
                    (outcome["status"] == "uncertain" and outcome.get("recorded_status") == "blocked")):
                break
            time.sleep(.05)
        if getattr(self, "overwrite_protected", False):
            if outcome["status"] == "uncertain":
                self.assertTrue(outcome.get("reconciliation_required"), outcome)
                self.assertEqual("observe", outcome.get("next_action"), outcome)
                outcome = outcome["last_result"]
            self.assertEqual("blocked", outcome["status"], outcome)
            self.assertFalse((run / "completion.json").exists())
            return
        self.assertEqual("completed", outcome["status"], outcome)
        self.assertEqual("after\n", self.source.read_text())
        if reconcile == "deleted":
            self.assertFalse((self.repo / "new-file.txt").exists())
        elif adopt or (reconcile and reconcile not in {"technical", "interrupted"}):
            self.assertEqual("new content\n", (self.repo / "new-file.txt").read_text())
        if reconcile:
            decisions = list((run / "api/author").glob("*/retry-decision.json"))
            failures = {json.loads(decision.read_text())["failure"] for decision in decisions}
            expected = ({"invalid-handoff", "scope-reconciliation"} if reconcile == "mixed" else
                        {"author-interrupted" if reconcile == "interrupted" else
                         "invalid-handoff" if reconcile == "technical" else "scope-reconciliation"})
            self.assertEqual(expected, failures)
        self.assertEqual("verified", workflow.history(run / "api")[-1][2]["status"])
        self.assertEqual("valid", workflow.validate_history(contract, "api")["status"])
        validations = list((self.project / "plans/.proposal-operations").glob("*/contract-validation.json"))
        self.assertEqual(1, len(validations))
        again = subprocess.run(args, cwd=self.project, capture_output=True, text=True, timeout=60)
        self.assertEqual(0, again.returncode, again.stderr)
        self.assertEqual("completed", json.loads(again.stdout)["status"])
        shared_input.write_text("changed dependency\n")
        stale = subprocess.run(args, cwd=self.project, capture_output=True, text=True, timeout=60)
        if stale.returncode == 0:
            observed = json.loads(stale.stdout)
            self.assertEqual("uncertain", observed.get("status"), observed)
            self.assertTrue(observed.get("reconciliation_required"), observed)
            reason = observed["reason"].lower()
        else:
            reason = json.loads(stale.stderr)["reason"].lower()
        self.assertTrue("input" in reason or (self.repo == self.project and "source states differ" in reason), reason)

    def exercise_auto_completes_consumer_handoff(self, cross=False, drift=False, excluded=False, cross_empirical=False, wrong_dependency=False):
        original = "Update producer and synchronize consumer"
        run = self.project / "plans/.fix-runs/handoff"
        consumer = self.root / "service"
        consumer.mkdir()
        (consumer / "source.txt").write_text("before\n")
        if hasattr(self, "prepare_handoff_consumer"):
            self.prepare_handoff_consumer(consumer)
        repos = ["api", "service"]
        producer_file, consumer_file = self.source.resolve(), (consumer / "source.txt").resolve()
        check = lambda identifier: {"id": identifier, "kind": "empirical", "verification": "command passes",
                                    "argv": [sys.executable, "-I", "-B", "-c", "print('passed')"]}
        criteria = [{"id": "fix.ac-1", "mandatory": True, "repos": ["api"], "kind": "static",
                     "requirement": "producer result", "source": "request", "verification": "inspect source",
                     "environment": "fixture", "data_scope": "null"},
                    {"id": "fix.ac-2", "mandatory": True, "repos": ["service"], "kind": "empirical",
                     "requirement": "consumer synchronization", "source": "request", "verification": "compare artifacts",
                     "environment": "fixture", "data_scope": "null"}]
        if cross:
            criteria.append({"id": "fix.cross", "mandatory": True, "repos": ["api", "service"],
                "assessment_repo": "service", "kind": "empirical" if cross_empirical else "static", "requirement": "producer and consumer agree",
                "source": "request", "verification": "inspect both sources", "environment": "fixture", "data_scope": "null"})
        comparison = "import pathlib,sys; assert pathlib.Path(sys.argv[1]).read_bytes() == pathlib.Path(sys.argv[2]).read_bytes()"
        consumer_gate = {**check("gate.sync"), "argv": [sys.executable, "-I", "-B", "-c", comparison,
                         str(producer_file), str(consumer_file)], "input_paths": [str(producer_file), str(consumer_file)]}
        proposal = {"schema_version": 1, "source_sha256": hashlib.sha256(original.encode()).hexdigest(),
            "contract": {"criteria": criteria, "required_gates": {"api": [check("gate.build")], "service": [consumer_gate]},
                "pre_review_checks": {repo: [check("early.tests")] for repo in repos},
                "preflight_checks": {repo: [check("env.tests")] for repo in repos},
                "prerequisites": [], "cross_repo_contracts": [],
                "budget_work_items": {repo: "handoff-" + repo for repo in repos},
                "deliverables": {"api": [{"id": "package", "path": str(producer_file),
                                           "criterion_ids": ["fix.ac-1"], "required_at": {"scope": "repo"}}]},
                "repo_handoffs": [{"producer": "api", "consumer": "service", "deliverable_id": "package",
                    "producer_gate_id": "gate.build", "consumer_gate_id": "gate.sync",
                    "consumer_criterion_id": "fix.ac-2", "consumer_paths": ["source.txt"]}],
                "acceptance": {"original_scenario": "null input", "expected_behavior": "correct output",
                               "non_goals": "no unrelated changes", "mode": "improvement",
                               "criterion_ids": ["fix.ac-1", "fix.ac-2"]}},
            "scopes": {repo: {"scope": ["source.txt"], "source_scope": ["source.txt"], "excludes": []} for repo in repos}}
        if cross:
            proposal["contract"]["cross_repo_contracts"] = [{"criterion_id": "fix.cross"}]
        source = self.project / "handoff-proposal.json"
        source.write_text(json.dumps(proposal))
        body = json.loads(Path(self.review()).read_text())
        body["coverage"]["mandatory_passes"] = [{"id": name, "status": "inspected", "reason": "checked",
                                                   "sites": ["source.txt"]} for name in ("logic", "security", "coverage")]
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        checked = {"assessment": {"requirements_match": True, "criteria": [{"criterion_id": "fix.ac-1",
                    "implementation": "met", "verification": "verified", "reason": "inspected source",
                    "evidence_paths": ["evidence:inspection-1"]}]},
                   "static_evidence": [{"id": "inspection-1", "criterion_id": "fix.ac-1", "assertion": "correct source",
                       "sites": ["source.txt"], "environment": "fixture", "data_scope": "null"}]}
        consumer_checked = {"assessment": {"requirements_match": True, "criteria": [{"criterion_id": "fix.ac-2",
            "implementation": "met", "verification": "verified", "reason": "compared synchronized files",
            "evidence_paths": [str(run / "consumer-acceptance.json")]}]}, "static_evidence": []}
        if cross:
            consumer_checked["assessment"]["criteria"].append({"criterion_id": "fix.cross", "implementation": "met",
                "verification": "verified", "reason": "checked both sources", "evidence_paths":
                [str(run / "cross-acceptance.json") if cross_empirical else "evidence:cross-1"]})
            if not cross_empirical:
                consumer_checked["static_evidence"].append({"id": "cross-1", "criterion_id": "fix.cross",
                    "assertion": "sources agree", "sites": ["source.txt"], "environment": "fixture", "data_scope": "null"})
        dispatch = ('\nif prompt.startswith("RESULT_MODE=proposal"):\n'
                    '    answer=' + repr(json.dumps(proposal)) + '\n    role="planner-id"\n'
                    'elif prompt.startswith("Bound assessment inputs"):\n'
                    '    ctx=json.loads(prompt.splitlines()[1])\n'
                    '    if ctx["repo"] == "service":\n'
                    '        import hashlib,subprocess\n'
                    + (('        phase_path=next(line.split("=",1)[1] for line in prompt.splitlines() '
                        'if line.startswith("CROSS_REPO_CHECKER_PHASE_START="))\n'
                        '        phase=json.loads(pathlib.Path(phase_path).read_text())\n'
                        '        deps=phase["cross_repo_observation"]["dependencies"]\n'
                        '        assert len(deps)==1 and deps[0]["repo"]=="api"\n'
                        '        read_policy=json.loads(next(line.split("=",1)[1] for line in prompt.splitlines() '
                        'if line.startswith("CROSS_REPO_READ_POLICY_JSON=")))\n'
                        '        assert read_policy==' + repr({"api": ["private"] if excluded else []}) + '\n'
                        '        assert pathlib.Path(' + repr(str(producer_file)) + ').read_text()=="after\\n"\n'
                        + (('        import time\n        pathlib.Path(' + repr(str(run / "checker-waiting")) + ').touch()\n'
                            '        while not pathlib.Path(' + repr(str(run / "checker-release")) + ').exists(): time.sleep(.02)\n') if drift else '')) if cross else '') +
                    '        result=subprocess.run(' + repr(consumer_gate["argv"]) + ',capture_output=True,text=True,check=True)\n'
                    '        log=pathlib.Path(' + repr(str(run / "consumer-acceptance.log")) + '); log.write_text(result.stdout+result.stderr)\n'
                    '        manifest=ctx["source_manifest"]; digest=lambda p: hashlib.sha256(pathlib.Path(p).read_bytes()).hexdigest()\n'
                    '        evidence={"schema_version":2,"run_id":' + repr(run.name) + ',"repo":"service","criterion_id":"fix.ac-2",'
                    '"claims":[{"id":"fix.ac-2","assertion":"synchronized outputs match"}],"kind":"empirical",'
                    '"producer":"orchestrator","status":"passed","command":"compare artifacts","assertion":"outputs match",'
                    '"scenario":"null input","exit_code":result.returncode,"environment":"fixture","data_scope":"null",'
                    '"before_manifest":manifest,"after_manifest":manifest,"artifact_paths":[str(log)],'
                    '"artifact_hashes":{manifest:digest(manifest),str(log):digest(log)}}\n'
                    '        pathlib.Path(' + repr(str(run / "consumer-acceptance.json")) + ').write_text(json.dumps(evidence))\n'
                    + (('        producer_manifest=deps[0]["source_manifest"]\n'
                        + (('        forged=pathlib.Path(' + repr(str(run / "forged-producer.json")) + ')\n'
                            '        forged.write_bytes(pathlib.Path(producer_manifest).read_bytes())\n'
                            '        producer_manifest=str(forged)\n') if wrong_dependency else '') +
                        '        cross_log=pathlib.Path(' + repr(str(run / "cross-acceptance.log")) + '); cross_log.write_text(result.stdout+result.stderr)\n'
                        '        cross_evidence={"schema_version":2,"run_id":' + repr(run.name) + ',"repo":"service","criterion_id":"fix.cross",'
                        '"claims":[{"id":"fix.cross","assertion":"sources match"}],"kind":"empirical",'
                        '"producer":"orchestrator","status":"passed","command":"compare artifacts","assertion":"sources match",'
                        '"exit_code":result.returncode,"environment":"fixture","data_scope":"null",'
                        '"before_manifest":manifest,"after_manifest":manifest,"dependency_manifests":{"api":producer_manifest},'
                        '"artifact_paths":[str(cross_log),producer_manifest],'
                        '"artifact_hashes":{manifest:digest(manifest),str(cross_log):digest(cross_log),producer_manifest:digest(producer_manifest)}}\n'
                        '        pathlib.Path(' + repr(str(run / "cross-acceptance.json")) + ').write_text(json.dumps(cross_evidence))\n') if cross_empirical else '') +
                    '    answer=json.dumps(' + repr(checked) + ' if ctx["repo"] == "api" else ' + repr(consumer_checked) + ')\n    role="checker-id"\n'
                    'elif prompt.startswith("Bound review inputs"):\n'
                    '    import hashlib\n    ctx=json.loads(prompt.splitlines()[1])\n'
                    '    state=json.loads(pathlib.Path(ctx["state_path"]).read_text()); manifest=state.get("deliverable_manifest_path")\n'
                    '    review=json.loads(pathlib.Path(' + repr(str(self.response)) + ').read_text())\n'
                    '    review["review"]["repo"]=ctx["repo"]; review["review"]["source_fingerprint"]=state["source_fingerprint"]\n'
                    + ('    if ctx["repo"]=="service": review["review"]["coverage"]["read"].append("new-file.txt")\n'
                       if getattr(self, "handoff_scope_retry", False) else '') +
                    '    if manifest: review["review"]["deliverable_binding"]={"path":manifest,"sha256":hashlib.sha256(pathlib.Path(manifest).read_bytes()).hexdigest()}\n'
                    '    answer=json.dumps(review)\n    role="reviewer-id"\n'
                    'else:\n    role=None\n'
                    'if role:\n'
                    '    for e in [{"type":"thread.started","thread_id":role},'
                    '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                    '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                    '    sys.exit(0)\n')
        writer = author_script().replace('"criterion_id":"fix.ac-1"',
            '"criterion_id":("fix.ac-1" if task["repo"] == "api" else "fix.ac-2")')
        if getattr(self, "handoff_scope_retry", False):
            marker = self.root / "consumer-first-author-attempt"
            injection = ('first_consumer_attempt=False\n'
                         'if task["repo"]=="service":\n'
                         ' first_consumer_attempt=not pathlib.Path(' + repr(str(marker)) + ').exists()\n'
                         ' if first_consumer_attempt:\n'
                         '  pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                         '  (pathlib.Path(task["repo_path"])/"new-file.txt").write_text("new content\\n")\n'
                         ' else: call("adopt-edit", "new-file.txt")\n')
            writer = writer.replace('call("begin-edit", "source.txt")\n',
                                    injection + 'call("begin-edit", "source.txt")\n', 1)
            writer = writer.replace('call("scope-check")\n', 'if not first_consumer_attempt: call("scope-check")\n')
        if cross:
            writer = writer.replace('matrix = call("matrix", str(rows))',
                'if task["repo"] == "service":\n'
                ' data=json.loads(rows.read_text())\n'
                ' data.append({"criterion_id":"fix.cross","implementation":"source.txt",'
                '"assertion":"both agree","status":"unverified","reason":"independent acceptance pending","runs":[]})\n'
                ' rows.write_text(json.dumps(data))\n'
                'matrix = call("matrix", str(rows))')
        self.executable.write_text(writer.replace("prompt = sys.stdin.read()\n", "prompt = sys.stdin.read()\n" + dispatch))
        args = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py", "auto",
                "--workflow", "fix", "--run-dir", str(run), "--request", original,
                "--authorization", "Run autonomously", "--approved-at", (self.now - timedelta(minutes=1)).isoformat(),
                "--repositories", json.dumps([{"id": "api", "path": str(self.repo)},
                                              {"id": "service", "path": str(consumer)}]),
                "--read-policy", json.dumps({"read_excludes": {"api": ["private"]} if excluded else {}, "inherited_read_policy": None}),
                "--host", "codex", "--executable", str(self.executable)]
        launched = subprocess.run(args, cwd=self.project, capture_output=True, text=True, timeout=60)
        self.assertEqual(0, launched.returncode, launched.stderr)
        self.assertEqual("running", json.loads(launched.stdout)["status"])
        contract = str(run / "contract.json")
        limit = time.monotonic() + 180
        while time.monotonic() < limit and not (run / "operations/supervisor-config.json").exists():
            time.sleep(.05)
        self.assertTrue((run / "operations/supervisor-config.json").exists(), "controller was not started")
        self.addCleanup(supervisor.stop, contract)
        # Guarding every path under a read exclusion is substantially slower when
        # multiple end-to-end workers audit histories in parallel.
        limit = time.monotonic() + getattr(self, "handoff_timeout", 1200 if excluded else 480)
        outcome = {}
        changed = False
        while time.monotonic() < limit:
            outcome = supervisor.status(contract)
            if drift and not changed and (run / "checker-waiting").exists():
                producer_file.write_text("concurrent producer change\n")
                (run / "checker-release").touch()
                changed = True
            if outcome["status"] in {"blocked", "completed"}:
                break
            time.sleep(.25 if excluded else .05)
        if drift:
            self.assertTrue(changed)
            self.assertEqual("blocked", outcome.get("status"), outcome)
            self.assertEqual("concurrent producer change\n", producer_file.read_text())
            self.assertNotEqual("verified", workflow.history(run / "service")[-1][2]["status"])
            return
        if wrong_dependency:
            self.assertEqual("blocked", outcome.get("status"), outcome)
            self.assertIn("evidence differs from the checker source", outcome.get("reason", ""))
            self.assertNotEqual("verified", workflow.history(run / "service")[-1][2]["status"])
            return
        self.assertEqual("completed", outcome.get("status"), {"outcome": outcome,
            "states": {repo: [event[2]["status"] for event in workflow.history(run / repo)] for repo in repos}})
        self.assertEqual("verified", workflow.history(run / "api")[-1][2]["status"])
        consumer_history = workflow.history(run / "service")
        self.assertEqual(["initialized", "ready", "implemented", "pre-review-passed", "reviewed", "gates-passed", "verified"],
                         [event[2]["status"] for event in consumer_history])
        self.assertEqual("after\n", consumer_file.read_text())
        verified = consumer_history[-1][2]
        value = workflow.contract(contract)
        paths = workflow.validate_repo_handoff_consumption(value, "service", verified)
        self.assertTrue(paths)
        handoff_path = next(path for path in paths if "/handoffs/" in path)
        self.assertIn(handoff_path, verified["artifact_hashes"])
        self.assertEqual("valid", workflow.validate_history(contract, "service")["status"])
        if cross:
            assessment = json.loads(Path(verified["assessment_path"]).read_text())
            row = next(item for item in assessment["criteria"] if item["criterion_id"] == "fix.cross")
            evidence = json.loads(Path(row["evidence_paths"][0]).read_text())
            producer_manifest = Path(evidence["dependency_manifests"]["api"])
            self.assertEqual(workflow.sha(producer_manifest), verified["artifact_hashes"][str(producer_manifest)])
            original = producer_manifest.read_bytes()
            producer_manifest.write_bytes(original + b" ")
            try:
                with self.assertRaises(ValueError):
                    workflow.validate_history(contract, "service")
            finally:
                producer_manifest.write_bytes(original)
        self.source.write_text("producer changed after verification\n")
        try:
            self.assertTrue(workflow.validate_repo_handoff_consumption(value, "service", verified, current=False))
            self.assertEqual("valid", workflow.validate_history(contract, "service")["status"])
            with self.assertRaises(ValueError):
                workflow.validate_repo_handoff_consumption(value, "service", verified)
        finally:
            self.source.write_text("after\n")
