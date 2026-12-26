"""Run one initial whole-repository author and bind the resulting handoff."""

import fcntl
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


def publish_once(contract, path, value, *, inherited_policy=(), expected_contract_sha256=None):
    try:
        journal.publish(path, value, policy_contract=str(contract), inherited_policy=inherited_policy,
                        expected_contract_sha256=expected_contract_sha256)
    except FileExistsError:
        existing, _ = journal.read(path)
        if existing != value:
            raise ValueError("Existing implementation artifact differs from the current source or request")


def prepare_task(project, contract, value, repo, previous, identifier):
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


def advance(project_root, contract_path, repo, host, executable, *, verify_models=True):
    project, contract = Path(project_root), Path(contract_path)
    if not project.is_absolute() or not contract.is_absolute() or contract.name != "contract.json":
        raise ValueError("Implementation step requires absolute project and contract paths")
    value = workflow.contract(str(contract))
    if value.get("autonomy") is None or not value.get("telemetry_policy", {}).get("agent_implementation_required"):
        raise ValueError("Implementation requires an authorized operation-bound autonomous contract")
    if repo not in value["repos"] or value.get("from_review") or value.get("slice_schedules", {}).get(repo):
        raise ValueError("Initial whole-repository implementation is not valid for this run")
    operations = contract.parent / "operations"
    runtime.guard(contract, [project, Path(executable), operations, operations / "implementation-step.lock"])
    with workflow.state.open_directory(operations, create=True) as directory:
        fd = journal.descriptor_paths.open_shared_file("implementation-step.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                                                       0o600, dir_fd=directory)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            return _advance(project, contract, value, repo, host, executable, verify_models)
        finally:
            os.close(fd)


def select_attempt(project, contract, value, repo, previous_path, previous):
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
        end, _ = journal.read(end_path)
        if end.get("status") not in {"passed", "failed", "blocked", "interrupted"}:
            raise ValueError("Invalid recorded implementation phase status")
        recorded = phase.finish(project, contract, identifier, status=end["status"],
                                checkpoint_path=end.get("checkpoint_path"))
        if recorded.get("status") != "recorded":
            return identifier, number, {"status": "uncertain", "phase_id": identifier}
        prior_decision_path = contract.parent / repo / "author" / identifier / "retry-decision.json"
        runtime.guard(contract, [prior_decision_path])
        prior_decision = journal.read(prior_decision_path)[0] if phase.artifact_exists(prior_decision_path) else None
        # Preserve the category of an existing reconciliation decision, including one created by an older controller.
        evidence = contract.parent / repo / "author" / identifier / "evidence"
        failure = retry.failure_for_decision(recorded["observation"], evidence, prior_decision)
        if failure is None:
            if (end.get("status") == "blocked" and value.get("telemetry_policy", {}).get("non_git_inventory_required")
                    and retry.completed_handoff(recorded["observation"])):
                failure = "scope-reconciliation"
            else:
                return identifier, number, None
        scope_attempt = failure == "scope-reconciliation"
        used, allowed = (scope_used, scope_limit) if scope_attempt else (technical_used, limit)
        if used >= allowed:
            reason = ("Implementation scope reconciliation retries exhausted" if scope_attempt
                      else "Implementation technical retries exhausted")
            diagnostic = {}
            if value.get("telemetry_policy", {}).get("non_git_inventory_required"):
                try:
                    task_path = contract.parent / "tasks" / (identifier + ".json")
                    report = json.loads(artifact_helper(project, "--task", task_path, "scope-check", "--reconcile"))
                    paths = report.get("unowned_paths") if isinstance(report, dict) else None
                    if isinstance(paths, list) and paths and all(isinstance(item, str) for item in paths):
                        diagnostic["unregistered_paths"] = paths
                except (ValueError, OSError, KeyError):
                    pass
            return identifier, number, {"status": "blocked", "phase_id": identifier,
                "reason": reason, "failure": failure, **diagnostic,
                "technical_retries_used": technical_used, "technical_retries_limit": limit,
                "scope_reconciliation_retries_used": scope_used, "scope_reconciliation_retries_limit": scope_limit}
        task_path = contract.parent / "tasks" / (identifier + ".json")
        decision_path = contract.parent / repo / "author" / identifier / "retry-decision.json"
        next_id = base + "-retry-" + str(number + 1)
        next_task = operations / (next_id + "-task.json")
        runtime.guard(contract, [task_path, decision_path, next_task, Path(value["repo_paths"][repo])])
        decision = None
        if phase.artifact_exists(decision_path):
            decision, _ = journal.read(decision_path)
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
            if phase.artifact_exists(next_task):
                if scope_attempt:
                    scope_used += 1
                else:
                    technical_used += 1
                continue
        locks = journal.repository_locks.paths([value["repo_paths"][repo]], write=True)
        descriptors = journal.acquire_repository_locks(locks)
        try:
            try:
                reconciliation = None
                try:
                    artifact_helper(project, "--task", task_path, "scope-check")
                except ValueError:
                    if not value.get("telemetry_policy", {}).get("non_git_inventory_required"):
                        raise
                    reconciliation = json.loads(artifact_helper(project, "--task", task_path, "scope-check", "--reconcile"))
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
                if phase.artifact_exists(decision_path):
                    workflow.require(decision is not None, "Implementation retry decision appeared during inspection")
                    workflow.require(scope == decision["scope"] and source_scope == decision["source_scope"],
                                     "Implementation retry scope changed after its decision")
                    workflow.state.match_source(captured, decision["source"], workflow.repo_read_excludes(value, repo))
                    workflow.require(reconciliation == decision.get("reconciliation"),
                                     "Implementation reconciliation changed after its decision")
                    workflow.require(git_source == decision.get("git_source"), "Git retry source changed after its decision")
            except (ValueError, OSError, KeyError) as error:
                return identifier, number, {"status": "blocked", "phase_id": identifier,
                    "reason": "Implementation left changes or an unresolved scope: " + str(error), "failure": failure}
            decision = {"schema_version": 1, "phase_id": identifier, "state_path": str(previous_path),
                        "state_sha256": state_hash, "phase_end_sha256": workflow.guarded_sha(end_path, value),
                        "task_sha256": workflow.guarded_sha(task_path, value), "failure": failure,
                        "scope": scope, "source_scope": source_scope, "source": captured}
            if reconciliation is not None:
                decision["reconciliation"] = reconciliation
            if git_source is not None:
                decision["git_source"] = git_source
            with workflow.state.open_directory(decision_path.parent, create=True):
                pass
            publish_once(contract, decision_path, decision)
            if scope_attempt:
                scope_used += 1
            else:
                technical_used += 1
        finally:
            for descriptor in reversed(descriptors):
                os.close(descriptor)
    raise ValueError("Implementation retry selection failed")


def _advance(project, contract, value, repo, host, executable, verify_models):
    events = workflow.history(contract.parent / repo, value)
    if not events or events[-1][2].get("status") != "ready":
        raise ValueError("Implementation requires a current ready state")
    workflow.validate_history(str(contract), repo)
    previous_path, previous = events[-1][1:]
    identifier, retry_number, stopped = select_attempt(project, contract, value, repo, previous_path, previous)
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
    retry_counts = {"technical_retries_used": 0, "scope_reconciliation_retries_used": 0}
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
                and retry_counts[key] >= value.get("autonomy", {}).get("technical_retries", 0)):
            retry_counts[key] += 1
    metadata = contract.parent / "run.json"
    runtime.guard(contract, [metadata])
    metadata_record, metadata_hash = journal.read(metadata)
    started = response.validate_run_metadata(metadata_record, value, require=workflow.require, timestamp=workflow.timestamp)
    if started > workflow.timestamp(previous["at"]):
        raise ValueError("Implementation ready state predates the run")
    task_path, evidence = prepare_task(project, contract, value, repo, previous, identifier)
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
            if verify_models:
                review.ensure_models(project, contract, host)
            try:
                worker = phase.start(project, contract, identifier, "implement", repo, host, executable, prompt)
            except ValueError:
                marker, *_ = load("author_preintent_retry").paths(contract, identifier)
                if phase.artifact_exists(marker):
                    return {"status": "running", "phase_id": identifier}
                raise
            return {"status": "running", "phase_id": identifier, "worker_pid": worker["worker_pid"]}
        observation = phase.agent_operation.inspect(operations, identifier)
        if observation["status"] == "absent":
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
            artifact_helper(project, "--task", task_path, "scope-check")
        except ValueError as error:
            phase.finish(project, contract, identifier, status="blocked")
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
            publish_once(contract, checkpoint, response.checkpoint(identifier, observation["agent"]["session_id"],
                                                                    matrix, draft, task_path,
                                                                    hash_file=journal.file_sha256))
            outcome = "passed"
        except (ValueError, KeyError, TypeError):
            outcome = "blocked"
        recorded = phase.finish(project, contract, identifier, status=outcome,
                                checkpoint_path=str(checkpoint) if outcome == "passed" else None)
        if recorded["status"] != "recorded":
            return {"status": recorded["status"], "phase_id": identifier}
        if retry.technical_failure(recorded["observation"], evidence=evidence) is not None:
            return _advance(project, contract, value, repo, host, executable, verify_models)
    boundary, _ = journal.read(end)
    recorded = phase.finish(project, contract, identifier, status=boundary["status"],
                            checkpoint_path=boundary.get("checkpoint_path"))
    observation = recorded["observation"]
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
    artifact_helper(project, "--task", task_path, "scope-check")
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
    artifact_helper(project, "--task", task_path, "capsule", draft, "--agent-id", boundary["agent_id"], "--out", capsule)
    scope = workflow.scope_input(previous["scope_path"], value)
    source_scope = workflow.scope_input(previous["source_scope_path"], value)
    captured = workflow.state.capture(value["repo_paths"][repo], sorted(set(scope) | set(source_scope)),
                                     previous.get("excludes", []), workflow.repo_read_excludes(value, repo),
                                     policies=workflow.read_policy(value))
    manifest = contract.parent / repo / "author" / identifier / "source.json"
    runtime.guard(contract, [manifest])
    publish_once(contract, manifest, captured)
    request_path = contract.parent / repo / "author" / identifier / "transition-request.json"
    request = {"status": "implemented", "source_manifest": str(manifest), "matrix_path": str(matrix),
               "original_agent_id": boundary["agent_id"], "implementation_phase_id": identifier,
               "implementation_task_path": str(task_path), "implementation_capsule_path": str(capsule)}
    runtime.guard(contract, [request_path])
    publish_once(contract, request_path, request)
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
        review.helper(project, "transition", "--contract", contract, "--repo", repo, "--file", request_path, "--out", out)
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)
    return {"status": "implemented", "phase_id": identifier, "state_path": str(out), **retry_counts,
            "capsule_path": str(capsule), "matrix_path": str(matrix)}
