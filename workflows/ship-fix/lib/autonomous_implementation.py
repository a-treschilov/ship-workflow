"""Run one initial whole-repository author and bind the resulting handoff."""

import fcntl
from datetime import datetime, timedelta, timezone
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys


def load(name):
    spec = importlib.util.spec_from_file_location("ship_auto_implementation_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


review = load("autonomous_review")
response = load("agent_implementation_result")
retry = load("agent_implementation_retry")
workflow = review.workflow
phase = review.phase
journal = review.journal
runtime = phase.agent_operation.runtime_access
ARTIFACTS = ".agents/workflows/ship-fix/scripts/ship_artifacts.py"


def artifact_helper(project, *args):
    argv = [sys.executable, "-I", "-B", ARTIFACTS]
    options = {}
    active = runtime.state.controller_binding.current()
    if active is not None:
        if active["contract_sha256"] is None:
            raise ValueError("Artifact helper needs a selected contract hash")
        argv.append("--access-binding-stdin")
        options["input"] = json.dumps(active)
    completed = subprocess.run([*argv, *map(str, args)], cwd=project,
                               capture_output=True, text=True, errors="replace", **options)
    if completed.returncode:
        raise ValueError("Implementation artifact helper failed: " + (completed.stderr or completed.stdout).strip())
    return completed.stdout


def publish_once(contract, path, value, *, inherited_policy=(), expected_contract_sha256=None, before_link=None):
    try:
        journal.publish(path, value, policy_contract=str(contract), inherited_policy=inherited_policy,
                        expected_contract_sha256=expected_contract_sha256, before_link=before_link)
    except FileExistsError:
        existing, _ = journal.read(path)
        if existing != value:
            raise ValueError("Existing implementation artifact differs from the current source or request")


def prepare_task(project, contract, value, repo, previous, identifier, *, allow_create=True):
    task_path = contract.parent / "tasks" / (identifier + ".json")
    evidence = contract.parent / repo / "author" / identifier / "evidence"
    required = ("scope_path", "source_scope_path", "baseline_dir", "source_manifest")
    if any(not previous.get(key) for key in required):
        raise ValueError("Ready state lacks implementation scope, baseline or source")
    runtime.guard(contract, [project / ARTIFACTS, task_path, evidence, *(Path(previous[key]) for key in required)])
    normalized = {key: str(workflow.guarded_resolve(Path(previous[key]).absolute(), value)) for key in
                  ("scope_path", "source_scope_path", "baseline_dir")}
    expected = {"contract": str(contract), "repo": repo, "repo_path": value["repo_paths"][repo],
                "baseline_dir": normalized["baseline_dir"], "touched": normalized["scope_path"], "write_scope": ["**"],
                "evidence_dir": str(evidence), "scope_file": normalized["scope_path"],
                "source_scope": normalized["source_scope_path"]}
    if not phase.artifact_exists(task_path):
        if not allow_create:
            raise ValueError("Prepared implementation task is missing")
        artifact_helper(project, "init-task", "--contract", contract, "--repo", repo, "--touched", previous["scope_path"],
                        "--baseline", previous["baseline_dir"], "--evidence-dir", evidence, "--out", task_path,
                        "--scope-file", previous["scope_path"], "--source-scope", previous["source_scope_path"])
    task, _ = journal.read(task_path)
    if not isinstance(task, dict):
        raise ValueError("Invalid prepared implementation task")
    if task != expected:
        fields = sorted(key for key in set(expected) | set(task) if expected.get(key) != task.get(key))
        raise ValueError("Prepared implementation task differs from the ready state: " + ", ".join(fields))
    return task_path, evidence


def validate_scope_reconciliation(report):
    if (not isinstance(report, dict) or report.get("schema_version") != 1
            or not isinstance(report.get("unowned_paths"), list) or not report["unowned_paths"]
            or not all(isinstance(item, str) and item for item in report["unowned_paths"])
            or not isinstance(report.get("source"), dict) or not isinstance(report.get("inventory"), dict)):
        raise ValueError("No verified unregistered changes require scope reconciliation")
    return report


def observe_scope_reconciliation(project, task_path):
    report = json.loads(artifact_helper(project, "--task", task_path, "scope-check", "--reconcile", "--observe-only"))
    return validate_scope_reconciliation(report)


def validate_recorded_retry(contract, value, repo, previous_path, previous, decision,
                            decision_path, decision_hash, next_id):
    report = decision.get("reconciliation")
    if report is not None:
        report = validate_scope_reconciliation(report)
    operations = Path(contract).parent / "operations"
    start_path = Path(contract).parent / "telemetry" / (next_id + "-start.json")
    declaration_path = operations / (next_id + "-dispatch.json")
    metadata = Path(contract).parent / "run.json"
    runtime.guard(contract, [operations, start_path, declaration_path, metadata, decision_path,
                             operations / (next_id + "-task.json")])
    policies = workflow.read_policy(value)
    if policies:
        workflow.state.guard_excluded_paths(Path(__file__).resolve().parent, policies, scope=True, pinned=True)
    start, start_hash = journal.read(start_path)
    declaration, _ = journal.read(declaration_path)
    _, metadata_hash = journal.read(metadata)
    task = phase.agent_operation.load_task(operations, next_id, check_live_role=False)
    phase.agent_operation.validate_dispatch(task, declaration, start)
    if workflow.guarded_sha(decision_path, value) != decision_hash:
        raise ValueError("Recorded author reconciliation changed during observation")
    if (not isinstance(start, dict) or start.get("event") != "phase-start" or start.get("phase") != "implement"
            or start.get("phase_id") != next_id or start.get("repo") != repo
            or start.get("run_id") != value["run_id"] or start.get("workflow") != value["workflow"]):
        raise ValueError("Recorded author reconciliation changed after the next attempt started")
    handoff_ref = None
    if (value.get("telemetry_policy", {}).get("agent_handoff_binding_required")
            and any(item.get("consumer") == repo for item in value.get("repo_handoffs", []))):
        binding = workflow.repo_handoffs.validate_capture({**value, "_contract_path": str(contract)}, repo,
            previous_path, previous, workflow=workflow, journal=journal, as_of=start["at"])
        handoff_ref = {"path": binding["handoff_path"], "sha256": binding["handoff_sha256"]}
        workflow.require(task["prompt"].splitlines().count(workflow.repo_handoffs.reference_marker(handoff_ref)) == 1,
                         "Implementer task does not bind the producer handoff")
    _, expected_source = workflow.agent_implementation_proof_module.prior_retry_paths(
        str(contract), value, repo, previous_path, previous, next_id, start, metadata_hash,
        access=workflow.implementation_proof_access(), handoff_workflow=workflow if handoff_ref else None,
        handoff_reference=handoff_ref)
    source = start.get("repair_source")
    if not isinstance(source, dict) or not isinstance(source.get("manifest"), dict):
        raise ValueError("Next author attempt lacks its recorded source")
    workflow.state.match_source(source["manifest"], expected_source, workflow.repo_read_excludes(value, repo))
    if workflow.guarded_sha(decision_path, value) != decision_hash or journal.read(start_path)[1] != start_hash:
        raise ValueError("Recorded author reconciliation changed during observation")
    return report


def prompt_for(project, contract, value, repo, previous_path, previous, task_path, identifier, metadata_hash, handoff=None):
    metadata = contract.parent / "run.json"
    runtime.guard(contract, [metadata])
    amendments = response.effective_amendments(value, previous)
    runtime.guard(contract, [Path(item["path"]) for item in amendments])
    context = {"CONTRACT_PATH": str(contract), "REPO": repo, "REPO_PATH": value["repo_paths"][repo],
               "RUN_DIR": str(contract.parent), "TASK_PATH": str(task_path),
               "PROTOCOL_PATH": str(project / ".agents/workflows/ship-fix/PROTOCOL.md"),
               "HELPER_PATH": str(project / review.HELPER), "APPROVED_PLAN": value.get("approved_snapshot"),
               "RUN_METADATA": str(metadata),
               "EFFECTIVE_AMENDMENTS": amendments,
               "READ_EXCLUDES": workflow.repo_read_excludes(value, repo)}
    if handoff is not None:
        context["HANDOFF_PATH"] = handoff["path"]
        context["HANDOFF_SHA256"] = handoff["sha256"]
    retry_match = re.fullmatch(re.escape("auto-implement-" + workflow.guarded_sha(previous_path, value))
                               + r"-retry-([1-9][0-9]*)", identifier)
    if retry_match:
        number = int(retry_match.group(1))
        prefix = "auto-implement-" + workflow.guarded_sha(previous_path, value)
        prior = prefix if number == 1 else prefix + "-retry-" + str(number - 1)
        marker, *_ = load("author_preintent_retry").paths(contract, prior)
        runtime.guard(contract, [marker])
        retry_path = marker if phase.artifact_exists(marker) else contract.parent / repo / "author" / prior / "retry-decision.json"
        runtime.guard(contract, [retry_path])
        context["PREVIOUS_ATTEMPT"] = {"path": str(retry_path), "sha256": workflow.guarded_sha(retry_path, value)}
    return (response.bound_prompt(value, repo, previous_path, previous, task_path, metadata_hash)
            + "Implement the approved contract in the assigned repository. Read the approved plan snapshot when "
              "present; for a fix read the original run description and the contract's acceptance requirements. "
              "Read every effective amendment listed in the inputs. "
              "If PREVIOUS_ATTEMPT is present, read its recorded failure and inspect its partial work; correct "
              "the handoff or implementation and continue from the current files; "
              "do not assume the previous author completed the task. "
              "If it contains a reconciliation report, inspect each unregistered path and its preserved run-start "
              "baseline. Use adopt-edit only for changes needed by the approved task; preserve unfamiliar work "
              "and report unresolved ownership rather than guessing. Run scope-check again before handoff. "
              "Use the installed implementer role, "
              "first-touch baselines and artifact helpers. Preserve unrelated work and do not claim independent "
              "review or final acceptance. Return one JSON object with status done, blocked or interrupted; "
              "for done include absolute matrix and capsule draft paths in fields matrix and capsule. "
              "Put the matrix directly under the task's evidence/matrix directory with a .json suffix and the "
              "capsule draft under the task's evidence directory. Report genuine gaps, never invent proof.\n"
              "Invoke each workflow helper alone from the project root as "
              "python3 -I -B .agents/workflows/ship-fix/scripts/<script>.py ...; no cd, assignments, "
              "substitution, heredoc, pipe, redirection or command chaining.\n"
              "Inputs (JSON):\n" + json.dumps(context, ensure_ascii=True, sort_keys=True) + "\n"
            + (("Read the bound handoff and synchronize only the authorized consumer scope. "
                "Treat producer artifacts as read-only and preserve their verified versions.\n"
                + workflow.repo_handoffs.reference_marker(handoff) + "\n") if handoff is not None else "")
            + "SHIP_USAGE=" + json.dumps({"run_dir": str(contract.parent), "phase_id": identifier},
                                         ensure_ascii=True, separators=(",", ":")) + "\n")


def handoff_paths(contract, evidence, handoff):
    matrix, draft = Path(handoff["matrix"]), Path(handoff["capsule"])
    if not response.valid_handoff_paths(handoff, evidence):
        raise ValueError("Author handoff paths must remain in the assigned evidence directory")
    runtime.guard(contract, [matrix, draft])
    journal.file_sha256(matrix)
    journal.file_sha256(draft)
    return matrix, draft


def advance(project_root, contract_path, repo, host, executable, *, verify_models=True, observe_phase_id=None,
            before_dispatch=None, enforce_deadline=False):
    project, contract = Path(project_root), Path(contract_path)
    if not project.is_absolute() or not contract.is_absolute() or contract.name != "contract.json":
        raise ValueError("Implementation step requires absolute project and contract paths")
    observation_guard, deadline = None, None
    if observe_phase_id is not None or enforce_deadline:
        binding = workflow.state.controller_binding.current()
        if (not isinstance(binding, dict) or binding.get("contract_path") != str(contract)
                or not binding.get("contract_sha256")):
            return {"status": "uncertain", "phase_id": observe_phase_id, "reconciliation_required": True,
                    "reason": "Original controller binding is required to observe the author"}
        deadline = journal.autonomous_deadline(str(contract))
        if deadline is None:
            raise ValueError("Original autonomous deadline is unavailable")
        def observation_guard():
            if journal.autonomous_deadline(str(contract)) != deadline or datetime.now(timezone.utc) >= deadline:
                raise TimeoutError("Original autonomous deadline reached or changed")
        observation_guard()
    value = workflow.contract(str(contract))
    if value.get("autonomy") is None or not value.get("telemetry_policy", {}).get("agent_implementation_required"):
        raise ValueError("Implementation requires an authorized operation-bound autonomous contract")
    if repo not in value["repos"] or value.get("from_review") or value.get("slice_schedules", {}).get(repo):
        raise ValueError("Initial whole-repository implementation is not valid for this run")
    operations = contract.parent / "operations"
    runtime.guard(contract, [project, Path(executable), operations, operations / "implementation-step.lock"])
    if observe_phase_id is not None and not workflow.guarded_exists(operations / "implementation-step.lock", value):
        return {"status": "uncertain", "phase_id": observe_phase_id, "reconciliation_required": True,
                "reason": "Saved implementation lock is missing; operation requires reconciliation"}
    with workflow.state.open_directory(operations, create=observe_phase_id is None) as directory:
        if observe_phase_id is None:
            fd = journal.descriptor_paths.open_shared_file("implementation-step.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                                                           0o600, dir_fd=directory)
        else:
            try:
                fd = os.open("implementation-step.lock", os.O_RDWR | os.O_NOFOLLOW, dir_fd=directory)
            except FileNotFoundError:
                return {"status": "uncertain", "phase_id": observe_phase_id, "reconciliation_required": True,
                        "reason": "Saved implementation lock is missing; operation requires reconciliation"}
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | (fcntl.LOCK_NB if observe_phase_id is not None or enforce_deadline else 0))
            except BlockingIOError:
                return {"status": "uncertain", "phase_id": observe_phase_id, "reconciliation_required": True,
                        "next_action": "observe", "reason": "Existing implementation observation is busy"}
            return _advance(project, contract, value, repo, host, executable, verify_models, observe_phase_id,
                            observation_guard, before_dispatch, deadline)
        finally:
            os.close(fd)


def select_attempt(project, contract, value, repo, previous_path, previous, *, observe_phase_id=None,
                   publication_guard=None, deadline=None, require_existing=False):
    project = Path(project)
    state_hash = workflow.guarded_sha(previous_path, value)
    base = "auto-implement-" + state_hash
    limit = value.get("autonomy", {}).get("technical_retries", 0)
    scope_limit = value.get("autonomy", {}).get("scope_reconciliation_retries", 0)
    recovery_limit = value.get("autonomy", {}).get("recovery_retries", 0)
    technical_used = 0
    scope_used = 0
    operations = contract.parent / "operations"
    for number in range(limit + scope_limit + recovery_limit + 1):
        identifier = base if number == 0 else base + "-retry-" + str(number)
        if identifier == observe_phase_id:
            return identifier, number, None
        end_path = contract.parent / "telemetry" / (identifier + "-end.json")
        author_preintent = load("author_preintent_retry")
        marker, *_ = author_preintent.paths(contract, identifier)
        runtime.guard(contract, [end_path, marker])
        if phase.artifact_exists(marker):
            try:
                author_preintent.validate(contract, value, repo, identifier, previous_path, workflow=workflow,
                                          journal=journal, agent=phase.agent_operation)
            except BlockingIOError:
                return identifier, number, {"status": "running", "phase_id": identifier}
            if technical_used >= limit:
                if recovery_limit:
                    runtime.guard(contract, [Path(__file__).with_name("author_recovery_proof.py")])
                recovered = load("author_recovery_proof").successful(contract, value, repo, state_hash, identifier,
                    live=False, guard_path=workflow.guard_path) if recovery_limit else None
                if recovered is None:
                    return identifier, number, {"status": "blocked", "phase_id": identifier,
                        "reason": "Implementation technical retries exhausted", "failure": "pre-intent",
                        "technical_retries_used": technical_used, "technical_retries_limit": limit,
                        "scope_reconciliation_retries_used": scope_used, "scope_reconciliation_retries_limit": scope_limit}
            else:
                technical_used += 1
            continue
        if not phase.artifact_exists(end_path):
            decision_path = contract.parent / repo / "author" / identifier / "retry-decision.json"
            runtime.guard(contract, [decision_path, operations])
            if phase.artifact_exists(decision_path):
                raise ValueError("Implementation retry decision has no completed attempt")
            if workflow.guarded_exists(operations, value):
                for name in workflow.guarded_names(operations, value):
                    match = re.match(re.escape(base) + r"-retry-([1-9][0-9]*)(?:-|\.)", name)
                    if match and int(match.group(1)) > number:
                        raise ValueError("Implementation retry history has a missing earlier boundary")
            return identifier, number, None
        end, end_hash = journal.read(end_path)
        if end.get("status") not in {"passed", "failed", "blocked", "interrupted"}:
            raise ValueError("Invalid recorded implementation phase status")
        options = {"require_existing": True} if require_existing else {}
        recorded = phase.finish(project, contract, identifier, status=end["status"],
                                checkpoint_path=end.get("checkpoint_path"), **options)
        if require_existing and journal.read(end_path)[1] != end_hash:
            raise ValueError("Recorded author phase changed during observation")
        if recorded.get("status") != "recorded":
            return identifier, number, {"status": "uncertain", "phase_id": identifier}
        prior_decision_path = contract.parent / repo / "author" / identifier / "retry-decision.json"
        runtime.guard(contract, [prior_decision_path])
        prior_decision, prior_decision_hash = (journal.read(prior_decision_path)
                                               if phase.artifact_exists(prior_decision_path) else (None, None))
        # Preserve the category of an existing reconciliation decision, including one created by an older controller.
        evidence = contract.parent / repo / "author" / identifier / "evidence"
        failure = retry.failure_for_decision(recorded["observation"], evidence, prior_decision)
        scope_observation = None
        next_id = base + "-retry-" + str(number + 1)
        next_task = operations / (next_id + "-task.json")
        runtime.guard(contract, [next_task])
        next_exists = phase.artifact_exists(next_task)
        next_evidence = [operations / (next_id + "-dispatch.json"),
                         contract.parent / "telemetry" / (next_id + "-start.json"),
                         contract.parent / "telemetry" / (next_id + "-end.json")]
        if not isinstance(prior_decision, dict):
            runtime.guard(contract, next_evidence)
        if (not isinstance(prior_decision, dict)
                and (next_exists or any(phase.artifact_exists(path) for path in next_evidence))):
            return identifier, number, {"status": "blocked", "phase_id": identifier,
                "reason": "Author retry history cannot be verified: the prior retry decision is missing or invalid",
                "observation": recorded["observation"], "technical_retries_used": technical_used,
                "technical_retries_limit": limit, "scope_reconciliation_retries_used": scope_used,
                "scope_reconciliation_retries_limit": scope_limit}
        if next_exists:
            try:
                scope_observation = validate_recorded_retry(
                    contract, value, repo, previous_path, previous, prior_decision, prior_decision_path,
                    prior_decision_hash, next_id)
            except (OSError, ValueError, TypeError, KeyError) as error:
                context = ("Author scope cannot be reconciled: " if prior_decision.get("reconciliation") is not None
                           else "Author retry history cannot be verified: ")
                return identifier, number, {"status": "blocked", "phase_id": identifier,
                    "reason": context + str(error),
                    "observation": recorded["observation"], "technical_retries_used": technical_used,
                    "technical_retries_limit": limit, "scope_reconciliation_retries_used": scope_used,
                    "scope_reconciliation_retries_limit": scope_limit}
        if failure is None:
            if (end.get("status") == "blocked" and value.get("telemetry_policy", {}).get("non_git_inventory_required")
                    and retry.completed_handoff(recorded["observation"])):
                task_path = contract.parent / "tasks" / (identifier + ".json")
                runtime.guard(contract, [project / ARTIFACTS, task_path, next_task])
                try:
                    if scope_observation is None:
                        scope_observation = observe_scope_reconciliation(project, task_path)
                except (OSError, ValueError, TypeError, KeyError) as error:
                    return identifier, number, {"status": "blocked", "phase_id": identifier,
                        "reason": "Author scope cannot be reconciled: " + str(error),
                        "observation": recorded["observation"], "technical_retries_used": technical_used,
                        "technical_retries_limit": limit, "scope_reconciliation_retries_used": scope_used,
                        "scope_reconciliation_retries_limit": scope_limit}
                failure = "scope-reconciliation"
            else:
                return identifier, number, None
        scope_attempt = failure == "scope-reconciliation"
        used, allowed = (scope_used, scope_limit) if scope_attempt else (technical_used, limit)
        if used >= allowed:
            reason = ("Implementation scope reconciliation retries exhausted" if scope_attempt
                      else "Implementation technical retries exhausted")
            diagnostic = {}
            if scope_observation is not None:
                diagnostic["unregistered_paths"] = scope_observation["unowned_paths"]
                diagnostic["diagnostic"] = {"inventory": scope_observation["inventory"]}
            elif value.get("telemetry_policy", {}).get("non_git_inventory_required"):
                try:
                    task_path = contract.parent / "tasks" / (identifier + ".json")
                    runtime.guard(contract, [project / ARTIFACTS, task_path])
                    report = observe_scope_reconciliation(project, task_path)
                    diagnostic["unregistered_paths"] = report["unowned_paths"]
                except (ValueError, OSError, TypeError, KeyError):
                    pass
            return identifier, number, {"status": "blocked", "phase_id": identifier,
                "reason": reason, "failure": failure, **diagnostic,
                "technical_retries_used": technical_used, "technical_retries_limit": limit,
                "scope_reconciliation_retries_used": scope_used, "scope_reconciliation_retries_limit": scope_limit}
        task_path = contract.parent / "tasks" / (identifier + ".json")
        decision_path = contract.parent / repo / "author" / identifier / "retry-decision.json"
        runtime.guard(contract, [task_path, decision_path, next_task, Path(value["repo_paths"][repo])])
        decision = None
        decision_exists = phase.artifact_exists(decision_path)
        if phase.artifact_exists(next_task) != next_exists:
            raise ValueError("Recorded implementation retry history changed during observation")
        if prior_decision_hash is not None and not decision_exists:
            return identifier, number, {"status": "blocked", "phase_id": identifier,
                "reason": "Author retry history cannot be verified: the prior retry decision disappeared",
                "observation": recorded["observation"], "technical_retries_used": technical_used,
                "technical_retries_limit": limit, "scope_reconciliation_retries_used": scope_used,
                "scope_reconciliation_retries_limit": scope_limit}
        if decision_exists:
            decision, decision_hash = journal.read(decision_path)
            if decision_hash != prior_decision_hash:
                raise ValueError("Recorded implementation retry decision changed during observation")
            source = decision.get("source") if isinstance(decision, dict) else None
            if (not isinstance(decision, dict) or decision.get("schema_version") != 1
                    or decision.get("phase_id") != identifier or decision.get("state_path") != str(previous_path)
                    or decision.get("state_sha256") != state_hash or decision.get("phase_end_sha256") != workflow.guarded_sha(end_path, value)
                    or decision.get("task_sha256") != workflow.guarded_sha(task_path, value)
                    or decision.get("failure") != failure or not isinstance(decision.get("scope"), list)
                    or not set(previous.get("scope", [])) <= set(decision["scope"])
                    or not isinstance(decision.get("source_scope"), list)
                    or not set(previous.get("source_scope", [])) <= set(decision["source_scope"]) or not isinstance(source, dict)
                    or not isinstance(source.get("files"), dict)
                    or not all(key in source for key in ("repo_path", "head", "files"))
                    or source.get("fingerprint") != workflow.state.digest({key: source[key] for key in ("repo_path", "head", "files")})):
                raise ValueError("Recorded implementation retry decision changed")
            baseline = workflow.event_manifest(value, repo, previous)
            workflow.require(source.get("repo_path") == baseline.get("repo_path") and source.get("head") == baseline.get("head"),
                             "Implementation retry changed its repository or baseline revision")
            if next_exists:
                if (not phase.artifact_exists(next_task)
                        or workflow.guarded_sha(decision_path, value) != prior_decision_hash):
                    raise ValueError("Recorded implementation retry history changed during observation")
                if scope_attempt:
                    scope_used += 1
                else:
                    technical_used += 1
                continue
        if observe_phase_id is not None:
            return identifier, number, {"status": "uncertain", "phase_id": identifier,
                "reconciliation_required": True, "reason": "Earlier author retry is not fully recorded"}
        locks = journal.repository_locks.paths([value["repo_paths"][repo]], write=True)
        wait_until = min(deadline, datetime.now(timezone.utc) + timedelta(seconds=1)) if deadline else None
        try:
            descriptors = journal.acquire_repository_locks(locks, deadline=wait_until.isoformat() if wait_until else None)
        except TimeoutError:
            if publication_guard is None:
                raise
            publication_guard()
            return identifier, number, {"status": "running", "phase_id": identifier,
                "reason": "Waiting for the author retry repository lock"}
        try:
            try:
                reconciliation = None
                try:
                    args = ["--task", task_path, "scope-check"]
                    if publication_guard is not None:
                        args.append("--autonomous-deadline")
                    artifact_helper(project, *args)
                except ValueError:
                    if not value.get("telemetry_policy", {}).get("non_git_inventory_required"):
                        raise
                    args = ["--task", task_path, "scope-check", "--reconcile"]
                    if publication_guard is not None:
                        args.append("--autonomous-deadline")
                    reconciliation = json.loads(artifact_helper(project, *args))
                    workflow.require(isinstance(reconciliation, dict) and reconciliation.get("schema_version") == 1
                                     and isinstance(reconciliation.get("unowned_paths"), list)
                                     and bool(reconciliation["unowned_paths"]), "Invalid reconciliation observation")
                if failure == "scope-reconciliation":
                    workflow.require(reconciliation is not None, "No unregistered changes require reconciliation")
                scope = workflow.scope_input(previous["scope_path"], value)
                source_scope = workflow.scope_input(previous["source_scope_path"], value)
                if not set(previous.get("scope", [])) <= set(scope) or not set(previous.get("source_scope", [])) <= set(source_scope):
                    raise ValueError("Touched or source scope changed")
                captured = workflow.state.capture(value["repo_paths"][repo], sorted(set(scope) | set(source_scope)),
                    previous.get("excludes", []), workflow.repo_read_excludes(value, repo), policies=workflow.read_policy(value))
                baseline = workflow.event_manifest(value, repo, previous)
                workflow.require(captured.get("repo_path") == baseline.get("repo_path") and captured.get("head") == baseline.get("head"),
                                 "Implementation retry changed its repository or baseline revision")
                events = workflow.history(contract.parent / repo, value)
                git_source = None
                if events and events[0][2].get("git_worktree_inventory_path") is not None:
                    git_author = workflow._load_internal("git_initial_author")
                    git_source = git_author.inventory.capture(value["repo_paths"][repo], contract.parent, value, repo,
                        workflow=workflow, deadline=journal.autonomous_deadline(str(contract)))
                    git_author.inventory.require_scoped_projection(git_source, captured, state=workflow.state,
                        read_excludes=workflow.repo_read_excludes(value, repo))
                    if reconciliation is not None:
                        workflow.require(reconciliation.get("source") == git_source, "Git reconciliation source changed")
                if decision is not None:
                    workflow.require(workflow.guarded_sha(decision_path, value) == prior_decision_hash,
                                     "Implementation retry decision changed during inspection")
                    workflow.require(scope == decision["scope"] and source_scope == decision["source_scope"],
                                     "Implementation retry scope changed after its decision")
                    workflow.state.match_source(captured, decision["source"], workflow.repo_read_excludes(value, repo))
                    workflow.require(reconciliation == decision.get("reconciliation"),
                                     "Implementation reconciliation changed after its decision")
                    workflow.require(git_source == decision.get("git_source"), "Git retry source changed after its decision")
            except (ValueError, OSError, KeyError) as error:
                if publication_guard is not None:
                    publication_guard()
                return identifier, number, {"status": "blocked", "phase_id": identifier,
                    "reason": "Implementation left changes or an unresolved scope: " + str(error), "failure": failure}
            new_decision = {"schema_version": 1, "phase_id": identifier, "state_path": str(previous_path),
                        "state_sha256": state_hash, "phase_end_sha256": workflow.guarded_sha(end_path, value),
                        "task_sha256": workflow.guarded_sha(task_path, value), "failure": failure,
                        "scope": scope, "source_scope": source_scope, "source": captured}
            if reconciliation is not None:
                new_decision["reconciliation"] = reconciliation
            if git_source is not None:
                new_decision["git_source"] = git_source
            if decision is not None:
                workflow.require(workflow.guarded_sha(decision_path, value) == prior_decision_hash
                                 and decision == new_decision, "Implementation retry decision changed during inspection")
            else:
                with workflow.state.open_directory(decision_path.parent, create=True):
                    pass
                publish_once(contract, decision_path, new_decision, before_link=publication_guard)
            if scope_attempt:
                scope_used += 1
            else:
                technical_used += 1
        finally:
            for descriptor in reversed(descriptors):
                os.close(descriptor)
    raise ValueError("Implementation retry selection failed")


def previous_retry_counts(contract, value, repo, previous_path, retry_number):
    counts = {"technical_retries_used": 0, "scope_reconciliation_retries_used": 0}
    base = "auto-implement-" + workflow.guarded_sha(previous_path, value)
    for number in range(retry_number):
        prior = base if number == 0 else base + "-retry-" + str(number)
        marker, *_ = load("author_preintent_retry").paths(contract, prior)
        runtime.guard(contract, [marker])
        path = marker if phase.artifact_exists(marker) else contract.parent / repo / "author" / prior / "retry-decision.json"
        runtime.guard(contract, [path])
        decision, _ = journal.read(path)
        key = "scope_reconciliation_retries_used" if decision.get("failure") == "scope-reconciliation" else "technical_retries_used"
        if not (key == "technical_retries_used" and phase.artifact_exists(marker)
                and counts[key] >= value.get("autonomy", {}).get("technical_retries", 0)):
            counts[key] += 1
    return counts


def _advance(project, contract, value, repo, host, executable, verify_models, observe_phase_id=None,
             observation_guard=None, before_dispatch=None, deadline=None):
    events = workflow.history(contract.parent / repo, value)
    if not events or events[-1][2].get("status") != "ready":
        raise ValueError("Implementation requires a current ready state")
    workflow.validate_history(str(contract), repo)
    previous_path, previous = events[-1][1:]
    finish_options = {"autonomous_deadline": True} if observation_guard is not None else {}
    if observe_phase_id is not None:
        binding = workflow.state.controller_binding.current()
        if (not isinstance(binding, dict) or binding.get("contract_path") != str(contract)
                or not binding.get("contract_sha256")):
            return {"status": "uncertain", "phase_id": observe_phase_id, "reconciliation_required": True,
                    "reason": "Original controller binding is required to observe the author"}
    identifier, retry_number, stopped = select_attempt(project, contract, value, repo, previous_path, previous,
                                                       observe_phase_id=observe_phase_id,
                                                       publication_guard=observation_guard, deadline=deadline,
                                                       require_existing=True)
    if observe_phase_id is not None:
        if identifier != observe_phase_id:
            raise ValueError("Saved author operation differs from the current implementation attempt")
        if stopped is not None:
            return stopped
    if stopped is not None:
        if stopped.get("status") == "blocked" and stopped.get("failure") == "pre-intent":
            try:
                runtime.guard(contract, [Path(__file__).with_name("author_host_diagnostic.py")])
                diagnostic = load("author_host_diagnostic").observe(contract, value, repo, previous_path, identifier,
                    workflow=workflow, journal=journal, runtime=runtime, agent=phase.agent_operation,
                    preintent=load("author_preintent_retry"))
            except (OSError, ValueError) as error:
                return {**stopped, "diagnostic": {"status": "unverified", "reason": str(error)}}
            if diagnostic is not None:
                if (value.get("autonomy") or {}).get("recovery_retries", 0) > 0:
                    runtime.guard(contract, [Path(__file__).with_name("recovery_probe.py")])
                    probe = load("recovery_probe")
                    check_id = probe.author_adapter(contract=contract, runtime=runtime).CHECK_ID
                    observation_id = probe.identifier(workflow.guarded_sha(previous_path, value), identifier,
                                                      check_id, "before", "")
                    task_path = contract.parent / "operations" / (observation_id + "-recovery-probe-task.json")
                    runtime.guard(contract, [task_path])
                    if diagnostic["condition"] != "available" or workflow.guarded_exists(task_path, value):
                        try:
                            observation = probe.observe(str(contract), repo, previous_path, identifier, check_id, "before")
                        except (OSError, ValueError) as error:
                            return {**stopped, "diagnostic": diagnostic,
                                    "dependency_observation": {"status": "unverified", "reason": str(error)}}
                        if observation["status"] in {"running", "uncertain"}:
                            return {**stopped, "status": observation["status"], "diagnostic": diagnostic,
                                    **({"reconciliation_required": True, "reason": observation.get("reason")}
                                       if observation.get("reconciliation_required") is True else {}),
                                    "dependency_observation": observation}
                        if observation["status"] == "unavailable":
                            return {**stopped, "diagnostic": diagnostic, "dependency_observation": observation,
                                    "blocker": observation_id}
                        return {**stopped, "diagnostic": diagnostic, "dependency_observation": observation}
                return {**stopped, "diagnostic": diagnostic}
        return stopped
    retry_counts = previous_retry_counts(contract, value, repo, previous_path, retry_number)
    metadata = contract.parent / "run.json"
    runtime.guard(contract, [metadata])
    metadata_record, metadata_hash = journal.read(metadata)
    started = response.validate_run_metadata(metadata_record, value, require=workflow.require, timestamp=workflow.timestamp)
    if started > workflow.timestamp(previous["at"]):
        raise ValueError("Implementation ready state predates the run")
    if observe_phase_id is not None:
        operation_task = contract.parent / "operations" / (identifier + "-task.json")
        prepared_task = contract.parent / "tasks" / (identifier + ".json")
        runtime.guard(contract, [operation_task, prepared_task])
        if not phase.artifact_exists(operation_task) or not phase.artifact_exists(prepared_task):
            return {"status": "uncertain", "phase_id": identifier, "reconciliation_required": True,
                    "reason": "Saved author task is missing; operation requires reconciliation"}
    task_path, evidence = prepare_task(project, contract, value, repo, previous, identifier)
    scope_args = ["--task", task_path, "scope-check"]
    if observation_guard is not None:
        scope_args.append("--autonomous-deadline")
    handoff_ref = None
    if (value.get("telemetry_policy", {}).get("agent_handoff_binding_required")
            and any(item.get("consumer") == repo for item in value.get("repo_handoffs", []))):
        binding = workflow.repo_handoffs.validate_capture(value, repo, previous_path, previous,
                                                          workflow=workflow, journal=journal, current=True)
        handoff_ref = {"path": binding["handoff_path"], "sha256": binding["handoff_sha256"]}
    operations = contract.parent / "operations"
    declaration = operations / (identifier + "-dispatch.json")
    task = operations / (identifier + "-task.json")
    end = contract.parent / "telemetry" / (identifier + "-end.json")
    runtime.guard(contract, [declaration, task, end])
    def record_dispatch():
        if observation_guard is not None:
            observation_guard()
        if before_dispatch is None:
            return
        if not Path(executable).is_file() or not os.access(executable, os.X_OK):
            request = operations / (identifier + "-worker-request.json")
            runtime.guard(contract, [request])
            absent = (not phase.artifact_exists(declaration) or
                      (not phase.artifact_exists(request) and
                       journal.inspect_current(operations, identifier).get("status") == "absent"))
            if absent:
                error = FileNotFoundError(2, "Selected host executable is missing or not executable", str(executable))
                error.phase_id, error.repo, error.phase = identifier, repo, "implement"
                raise error
        before_dispatch(identifier)
    if phase.artifact_exists(declaration):
        saved, _ = journal.read(declaration)
        prompt = saved.get("prompt")
        if not isinstance(prompt, str) or not prompt.startswith(response.bound_prompt(value, repo, previous_path, previous, task_path, metadata_hash)):
            raise ValueError("Recorded author dispatch does not bind the ready state")
        if handoff_ref is not None and prompt.splitlines().count(workflow.repo_handoffs.reference_marker(handoff_ref)) != 1:
            raise ValueError("Recorded author dispatch does not bind the producer handoff")
    else:
        prompt = prompt_for(project, contract, value, repo, previous_path, previous, task_path, identifier, metadata_hash, handoff_ref)
    if not phase.artifact_exists(end):
        if not phase.artifact_exists(task):
            if observe_phase_id is not None:
                return {"status": "uncertain", "phase_id": identifier, "reconciliation_required": True,
                        "reason": "Saved author task is missing; operation requires reconciliation"}
            if verify_models:
                review.ensure_models(project, contract, host)
            try:
                record_dispatch()
                worker = phase.start(project, contract, identifier, "implement", repo, host, executable, prompt)
            except ValueError:
                marker, *_ = load("author_preintent_retry").paths(contract, identifier)
                if phase.artifact_exists(marker):
                    return {"status": "running", "phase_id": identifier}
                raise
            return {"status": "running", "phase_id": identifier, "worker_pid": worker["worker_pid"]}
        observation = phase.agent_operation.inspect(operations, identifier)
        if observe_phase_id is not None and observation.get("binding_status") == "unverified":
            return {"status": "uncertain", "phase_id": identifier, "reconciliation_required": True,
                    "reason": observation.get("binding_reason", "Author worker binding is unverified"),
                    "observation": observation}
        if observation["status"] == "absent":
            if observe_phase_id is not None:
                return {"status": "uncertain", "phase_id": identifier, "reconciliation_required": True,
                        "reason": "Saved author operation is absent; operation requires reconciliation"}
            diagnostic = operations / (identifier + "-worker-stderr")
            runtime.guard(contract, [diagnostic])
            if phase.artifact_exists(diagnostic):
                with journal.open_regular(diagnostic) as handle:
                    error = handle.read().decode("utf-8", errors="replace")
                if error:
                    try:
                        load("author_preintent_retry").record(contract, value, repo, identifier, previous_path,
                            workflow=workflow, journal=journal, agent=phase.agent_operation)
                    except (ValueError, OSError) as exc:
                        return {"status": "blocked", "phase_id": identifier,
                                "reason": "Author source could not be reconciled: " + str(exc),
                                "diagnostic_path": str(diagnostic)}
                    return {"status": "running", "phase_id": identifier}
            if verify_models:
                review.ensure_models(project, contract, host)
            try:
                record_dispatch()
                worker = phase.start(project, contract, identifier, "implement", repo, host, executable, prompt)
            except ValueError:
                marker, *_ = load("author_preintent_retry").paths(contract, identifier)
                if phase.artifact_exists(marker):
                    return {"status": "running", "phase_id": identifier}
                raise
            return {"status": "running", "phase_id": identifier, "worker_pid": worker["worker_pid"]}
        if observation["status"] in {"running", "uncertain"}:
            return {"status": ("blocked" if observation.get("binding_status") == "unverified"
                               and observation["status"] == "uncertain" else observation["status"]),
                    "phase_id": identifier,
                    **({"reason": observation["binding_reason"], "observation": observation}
                       if observation.get("binding_status") == "unverified" else {})}
        try:
            artifact_helper(project, *scope_args)
        except ValueError as error:
            if observation_guard is not None:
                observation_guard()
            phase.finish(project, contract, identifier, status="blocked", **finish_options)
            if (value.get("telemetry_policy", {}).get("non_git_inventory_required")
                    and (retry.technical_failure(observation, evidence=evidence) is not None or retry.completed_handoff(observation))):
                return {"status": "running", "phase_id": identifier, "reason": "Reconciling interrupted author scope"}
            reason = str(error)
            agent = observation.get("agent")
            if isinstance(agent, dict):
                try:
                    reply = response.decode(agent.get("result"))
                    if reply.get("status") == "blocked" and isinstance(reply.get("reason"), str) and reply["reason"].strip():
                        reason += "; author reported: " + reply["reason"]
                except (ValueError, KeyError, TypeError):
                    pass
            return {"status": "blocked", "phase_id": identifier, "reason": reason}
        try:
            phase.agent_operation.require_phase_status(observation, "passed")
            handoff = response.decode(observation["agent"]["result"])
            if handoff["status"] != "done":
                raise ValueError("Author did not report completed implementation")
            matrix, draft = handoff_paths(contract, evidence, handoff)
            checkpoint = contract.parent / repo / "author" / identifier / "checkpoint.json"
            runtime.guard(contract, [checkpoint])
            checkpoint_value = response.checkpoint(identifier, observation["agent"]["session_id"],
                                                   matrix, draft, task_path, hash_file=journal.file_sha256)
        except (ValueError, KeyError, TypeError, FileNotFoundError):
            outcome = "blocked"
        else:
            publish_once(contract, checkpoint, checkpoint_value, before_link=observation_guard)
            outcome = "passed"
        if observation_guard is not None:
            observation_guard()
        recorded = phase.finish(project, contract, identifier, status=outcome,
                                checkpoint_path=str(checkpoint) if outcome == "passed" else None, **finish_options)
        if recorded["status"] != "recorded":
            return {"status": recorded["status"], "phase_id": identifier}
        if (observe_phase_id is None and
                retry.technical_failure(recorded["observation"], evidence=evidence) is not None):
            return _advance(project, contract, value, repo, host, executable, verify_models,
                            observation_guard=observation_guard, before_dispatch=before_dispatch, deadline=deadline)
    boundary, boundary_hash = journal.read(end)
    recorded = phase.finish(project, contract, identifier, status=boundary["status"],
                            checkpoint_path=boundary.get("checkpoint_path"), require_existing=True, **finish_options)
    if journal.read(end)[1] != boundary_hash:
        raise ValueError("Recorded author phase changed during observation")
    if recorded.get("status") != "recorded":
        return {"status": "uncertain", "phase_id": identifier, "reconciliation_required": True,
                "reason": "Recorded author result cannot be verified"}
    observation = recorded["observation"]
    if observe_phase_id is not None:
        failure = retry.technical_failure(observation, evidence=evidence)
        scope_observation = None
        if (failure is None and boundary.get("status") == "blocked"
                and value.get("telemetry_policy", {}).get("non_git_inventory_required")
                and retry.completed_handoff(observation)):
            try:
                scope_observation = observe_scope_reconciliation(project, task_path)
            except (OSError, ValueError, TypeError, KeyError) as error:
                return {"status": "blocked", "phase_id": identifier,
                        "reason": "Author scope cannot be reconciled: " + str(error), "observation": observation,
                        "technical_retries_limit": value.get("autonomy", {}).get("technical_retries", 0),
                        "scope_reconciliation_retries_limit": value.get("autonomy", {}).get("scope_reconciliation_retries", 0),
                        **retry_counts}
            failure = "scope-reconciliation"
        if failure is not None:
            technical_limit = value.get("autonomy", {}).get("technical_retries", 0)
            scope_limit = value.get("autonomy", {}).get("scope_reconciliation_retries", 0)
            scope_failure = failure == "scope-reconciliation"
            scope_evidence = ({"unregistered_paths": scope_observation["unowned_paths"],
                               "diagnostic": {"inventory": scope_observation["inventory"]}}
                              if scope_observation is not None else {})
            used = retry_counts["scope_reconciliation_retries_used" if scope_failure else "technical_retries_used"]
            limit = scope_limit if scope_failure else technical_limit
            if used >= limit:
                return {"status": "blocked", "phase_id": identifier,
                        "reason": ("Implementation scope reconciliation retries exhausted" if scope_failure else
                                   "Implementation technical retries exhausted"), "failure": failure,
                        "technical_retries_limit": technical_limit, "scope_reconciliation_retries_limit": scope_limit,
                        "observation": observation, **retry_counts, **scope_evidence}
            return {"status": "retry-ready", "phase_id": identifier, "state_path": str(previous_path),
                    "failure": failure, "technical_retries_limit": technical_limit,
                    "scope_reconciliation_retries_limit": scope_limit, **retry_counts, **scope_evidence}
    if boundary.get("status") != "passed":
        agent = observation.get("agent")
        if isinstance(agent, dict):
            try:
                reply = response.decode(agent.get("result"))
                if reply.get("status") in {"blocked", "interrupted"} and isinstance(reply.get("reason"), str) and reply["reason"].strip():
                    return {"status": "blocked", "phase_id": identifier, "phase_status": boundary.get("status"),
                            "reason": reply["reason"], "observation": observation, **retry_counts}
            except (ValueError, KeyError, TypeError):
                pass
        return {"status": "blocked", "phase_id": identifier, "phase_status": boundary.get("status"),
                "reason": "Implementation did not produce a completed handoff", "observation": observation}
    artifact_helper(project, *scope_args)
    handoff = response.decode(observation["agent"]["result"])
    if handoff["status"] != "done":
        raise ValueError("Passed implementation phase lacks a completed handoff")
    matrix, draft = handoff_paths(contract, evidence, handoff)
    checkpoint = evidence.parent / "checkpoint.json"
    runtime.guard(contract, [checkpoint])
    if (boundary.get("checkpoint_path") != str(checkpoint)
            or boundary.get("checkpoint_sha256") != journal.file_sha256(checkpoint)):
        raise ValueError("Implementation checkpoint changed after phase end")
    saved_checkpoint, _ = journal.read(checkpoint)
    if saved_checkpoint != response.checkpoint(identifier, boundary["agent_id"], matrix, draft, task_path,
                                                hash_file=journal.file_sha256):
        raise ValueError("Implementation handoff changed after phase end")
    capsule = evidence / "capsules" / (identifier + ".json")
    runtime.guard(contract, [matrix, draft, capsule])
    if observation_guard is not None:
        observation_guard()
    capsule_args = ["--task", task_path, "capsule", draft, "--agent-id", boundary["agent_id"], "--out", capsule]
    if observation_guard is not None:
        capsule_args.append("--autonomous-deadline")
    artifact_helper(project, *capsule_args)
    scope = workflow.scope_input(previous["scope_path"], value)
    source_scope = workflow.scope_input(previous["source_scope_path"], value)
    captured = workflow.state.capture(value["repo_paths"][repo], sorted(set(scope) | set(source_scope)),
                                     previous.get("excludes", []), workflow.repo_read_excludes(value, repo),
                                     policies=workflow.read_policy(value))
    manifest = contract.parent / repo / "author" / identifier / "source.json"
    runtime.guard(contract, [manifest])
    publish_once(contract, manifest, captured, before_link=observation_guard)
    request_path = contract.parent / repo / "author" / identifier / "transition-request.json"
    request = {"status": "implemented", "source_manifest": str(manifest), "matrix_path": str(matrix),
               "original_agent_id": boundary["agent_id"], "implementation_phase_id": identifier,
               "implementation_task_path": str(task_path), "implementation_capsule_path": str(capsule)}
    runtime.guard(contract, [request_path])
    publish_once(contract, request_path, request, before_link=observation_guard)
    out = contract.parent / repo / ("state-" + str(len(events) + 1) + ".json")
    descriptors = []
    if handoff_ref is not None:
        locks = phase.agent_operation.phase_locks(contract, value, {"repo": repo}, "implementer")
        deadline = journal.autonomous_deadline(str(contract))
        descriptors = journal.acquire_repository_locks(locks, deadline=deadline.isoformat() if deadline else None)
    try:
        if handoff_ref is not None:
            workflow.repo_handoffs.validate_capture(value, repo, previous_path, previous,
                                                     workflow=workflow, journal=journal, current=True)
        transition_args = ["transition", "--contract", contract, "--repo", repo, "--file", request_path, "--out", out]
        if observation_guard is not None:
            transition_args.append("--autonomous-deadline")
        review.helper(project, *transition_args)
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)
    return {"status": "implemented", "phase_id": identifier, "state_path": str(out), **retry_counts,
            "capsule_path": str(capsule), "matrix_path": str(matrix)}
