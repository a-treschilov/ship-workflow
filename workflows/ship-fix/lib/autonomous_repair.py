"""Run one bounded, journaled whole-repository review repair."""

import fcntl
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys


def load(name):
    spec = importlib.util.spec_from_file_location("ship_auto_repair_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


implementation = load("autonomous_implementation")
response = load("agent_repair_result")
retry = load("agent_repair_retry")
review = implementation.review
workflow = implementation.workflow
phase = implementation.phase
journal = implementation.journal
runtime = implementation.runtime


def prepare_plan(project, contract, value, repo, previous_path, previous, path, prior_capsule):
    runtime.guard(contract, [path])
    if not phase.artifact_exists(path):
        argv = [sys.executable, "-I", "-B", review.HELPER, "review-fix-next", "--contract", str(contract), "--repo", repo]
        if prior_capsule:
            argv += ["--capsule-path", prior_capsule]
        options = {}
        binding = runtime.state.controller_binding.current()
        if binding is not None:
            if binding["contract_sha256"] is None:
                raise ValueError("Review repair precheck needs a selected contract hash")
            argv.append("--access-binding-stdin")
            options["input"] = json.dumps(binding)
        completed = subprocess.run(argv, cwd=project, capture_output=True, text=True, errors="replace", **options)
        try:
            plan = json.loads(completed.stdout)
        except ValueError as error:
            raise ValueError("Review repair precheck returned no valid result: " + completed.stderr.strip()) from error
        if completed.returncode or plan.get("status") != "ready":
            return None, {"status": "blocked", "reason": "Review repair precheck did not authorize dispatch",
                          "precheck": plan}
        with workflow.state.open_directory(path.parent, create=True):
            pass
        implementation.publish_once(contract, path, plan)
    plan, _ = journal.read(path)
    current = previous.get("current_author_agent_id") or previous.get("original_agent_id")
    expected_action = "spawn" if prior_capsule else "resume"
    if (not isinstance(plan, dict) or plan.get("status") != "ready" or plan.get("role") != "implementer"
            or plan.get("action") != expected_action or not isinstance(plan.get("budget"), dict)
            or plan["budget"].get("exhausted") is not False or plan["budget"].get("source_matches_state") is not True
            or plan["budget"].get("state_sha256") != workflow.guarded_sha(previous_path, value)
            or not isinstance(plan.get("inputs"), dict)
            or plan["inputs"].get("state_sha256") != workflow.guarded_sha(previous_path, value)
            or workflow.guarded_resolve(plan["inputs"].get("state", ""), value) != workflow.guarded_resolve(previous_path, value)
            or workflow.guarded_resolve(plan["inputs"].get("review", ""), value) != workflow.guarded_resolve(previous["review_path"], value)
            or plan["inputs"].get("review_round") != previous.get("latest_review_round")
            or plan["inputs"].get("current_author_agent_id") != current
            or (prior_capsule and plan["inputs"].get("capsule") != prior_capsule)):
        raise ValueError("Recorded review repair precheck differs from the current state")
    return plan, None


def prepare_task(project, contract, value, repo, previous, identifier):
    author_dir = contract.parent / repo / "author" / identifier
    task_path, evidence, round_dir = contract.parent / "tasks" / (identifier + ".json"), author_dir / "evidence", author_dir / "round"
    fields = ("scope_path", "source_scope_path", "baseline_dir", "review_path", "source_manifest")
    if any(not previous.get(key) for key in fields):
        raise ValueError("Review repair lacks scope, baseline, source or findings")
    runtime.guard(contract, [project / implementation.ARTIFACTS, task_path, evidence, round_dir,
                             *(Path(previous[key]) for key in fields)])
    normalized = {key: str(workflow.guarded_resolve(Path(previous[key]).absolute(), value)) for key in fields[:-1]}
    expected = {"contract": str(contract), "repo": repo, "repo_path": value["repo_paths"][repo],
                "baseline_dir": normalized["baseline_dir"], "touched": normalized["scope_path"], "write_scope": ["**"],
                "evidence_dir": str(evidence), "scope_file": normalized["scope_path"],
                "source_scope": normalized["source_scope_path"], "findings": normalized["review_path"],
                "round_dir": str(round_dir)}
    if not phase.artifact_exists(task_path):
        implementation.artifact_helper(project, "init-task", "--contract", contract, "--repo", repo,
            "--touched", previous["scope_path"], "--baseline", previous["baseline_dir"], "--evidence-dir", evidence,
            "--out", task_path, "--scope-file", previous["scope_path"], "--source-scope", previous["source_scope_path"],
            "--findings", previous["review_path"], "--round-dir", round_dir)
    task, _ = journal.read(task_path)
    if task != expected:
        raise ValueError("Prepared repair task differs from the reviewed state")
    return task_path, evidence, round_dir


def prompt_for(project, contract, value, repo, previous_path, previous, task_path, identifier, prior_capsule):
    amendments = implementation.response.effective_amendments(value, previous)
    runtime.guard(contract, [Path(item["path"]) for item in amendments])
    context = {"CONTRACT_PATH": str(contract), "REPO": repo, "REPO_PATH": value["repo_paths"][repo],
               "RUN_DIR": str(contract.parent), "TASK_PATH": str(task_path), "FINDINGS_PATH": previous["review_path"],
               "ROUND": previous["latest_review_round"], "CAPSULE_PATH": prior_capsule,
               "MATRIX_PATH": previous.get("matrix_path"), "DELIVERABLE_MANIFEST": previous.get("deliverable_manifest_path"),
               "PROTOCOL_PATH": str(project / ".agents/workflows/ship-fix/PROTOCOL.md"),
               "EFFECTIVE_AMENDMENTS": amendments, "READ_EXCLUDES": workflow.repo_read_excludes(value, repo)}
    prefix = "auto-repair-" + workflow.guarded_sha(previous_path, value)
    matched = re.fullmatch(re.escape(prefix) + r"-retry-([1-9][0-9]*)", identifier)
    if matched:
        number = int(matched.group(1))
        prior = prefix if number == 1 else prefix + "-retry-" + str(number - 1)
        marker, *_ = load("repair_preintent_retry").paths(contract, repo, prior)
        runtime.guard(contract, [marker])
        retry_path = marker if phase.artifact_exists(marker) else contract.parent / repo / "author" / prior / "retry-decision.json"
        runtime.guard(contract, [retry_path])
        context["PREVIOUS_ATTEMPT"] = {"path": str(retry_path), "sha256": workflow.guarded_sha(retry_path, value)}
    return (response.bound_prompt(value, repo, previous_path, previous, task_path, prior_capsule)
            + "Repair every actionable finding in the current review using the installed implementer role. "
              "If PREVIOUS_ATTEMPT is present, inspect its partial work and continue from the current files; "
              "treat all findings as unresolved until verified with fresh evidence. "
              "Preserve first-touch baselines and existing work. Record real finding evidence with the artifact "
              "helper, produce the applied result and a capsule draft, and report gaps honestly. Return one JSON "
              "object with status done, blocked or interrupted; for done give absolute applied and capsule paths, "
              "and optionally an updated matrix path. Use only the task's assigned artifact directories.\n"
              "Invoke every workflow helper alone from the project root as "
              "python3 -I -B .agents/workflows/ship-fix/scripts/<script>.py ...; no cd, assignments, "
              "substitution, heredoc, pipe, redirection or command chaining.\n"
              "Inputs (JSON):\n" + json.dumps(context, ensure_ascii=True, sort_keys=True) + "\n"
            + ((retry.reference_marker(context["PREVIOUS_ATTEMPT"]) + "\n") if "PREVIOUS_ATTEMPT" in context else "")
            + "SHIP_USAGE=" + json.dumps({"run_dir": str(contract.parent), "phase_id": identifier},
                                         ensure_ascii=True, separators=(",", ":")) + "\n")


def handoff_paths(contract, evidence, round_dir, previous, handoff):
    applied, draft = Path(handoff["applied"]), Path(handoff["capsule"])
    matrix = Path(handoff["matrix"]) if handoff.get("matrix") is not None else None
    if (applied != round_dir / ("round-" + str(previous["latest_review_round"]) + "-applied.json")
            or not draft.is_relative_to(evidence) or ".." in draft.parts
            or (matrix is not None and (matrix.parent != evidence / "matrix" or matrix.suffix != ".json"))):
        raise ValueError("Repair handoff paths must remain in their assigned directories")
    paths = [applied, draft, *([matrix] if matrix else [])]
    runtime.guard(contract, paths)
    for path in paths:
        journal.file_sha256(path)
    return applied, draft, matrix


def verify_resume_role(project, contract, previous, host, author):
    identifier = previous.get("implementation_phase_id")
    if (not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", identifier)
            or previous.get("original_agent_id") != author
            or (previous.get("current_author_agent_id") or author) != author):
        raise ValueError("Resumed repair lacks the original bound author session")
    operations = contract.parent / "operations"
    role_path = project / (".codex/agents/implementer.toml" if host == "codex" else ".claude/agents/implementer.md")
    runtime.guard(contract, [operations / (identifier + "-task.json"), role_path])
    original = phase.agent_operation.load_task(operations, identifier, check_live_role=False)
    if (original.get("role") != "implementer" or original.get("host") != host
            or original.get("role_sha256") != journal.file_sha256(role_path)):
        raise ValueError("Resumed repair role differs from the original author session")


def advance(project_root, contract_path, repo, host, executable, *, verify_models=True):
    project, contract = Path(project_root), Path(contract_path)
    if not project.is_absolute() or not contract.is_absolute() or contract.name != "contract.json":
        raise ValueError("Review repair requires absolute project and contract paths")
    value = workflow.contract(str(contract))
    if (value.get("autonomy") is None or not value.get("telemetry_policy", {}).get("agent_repair_required")
            or value.get("from_review") or value.get("slice_schedules", {}).get(repo) or repo not in value["repos"]):
        raise ValueError("Review repair requires an authorized operation-bound unsliced contract")
    operations = contract.parent / "operations"
    runtime.guard(contract, [project, Path(executable), operations, operations / "repair-step.lock"])
    with workflow.state.open_directory(operations, create=True) as directory:
        fd = journal.descriptor_paths.open_shared_file("repair-step.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                                                       0o600, dir_fd=directory)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            return _advance(project, contract, value, repo, host, executable, verify_models)
        finally:
            os.close(fd)


def select_attempt(project, contract, value, repo, previous_path, previous):
    """Seal unfinished technical attempts without consuming a review-fix pass."""
    state_hash = workflow.guarded_sha(previous_path, value)
    base = "auto-repair-" + state_hash
    limit = value.get("autonomy", {}).get("technical_retries", 0)
    operations = contract.parent / "operations"
    for number in range(limit + 1):
        identifier = base if number == 0 else base + "-retry-" + str(number)
        end_path = contract.parent / "telemetry" / (identifier + "-end.json")
        decision_path = contract.parent / repo / "author" / identifier / "retry-decision.json"
        preintent = load("repair_preintent_retry")
        marker, *_ = preintent.paths(contract, repo, identifier)
        next_id = base + "-retry-" + str(number + 1)
        next_task = operations / (next_id + "-task.json")
        runtime.guard(contract, [end_path, decision_path, next_task, marker])
        if phase.artifact_exists(marker):
            try:
                retirement_evidence = preintent.validate(contract, value, repo, identifier, previous_path,
                                                         workflow=workflow, journal=journal, agent=phase.agent_operation)
            except BlockingIOError:
                return identifier, number, {"status": "running", "phase_id": identifier}
            if number == limit:
                return identifier, number, {"status": "blocked", "phase_id": identifier,
                    "reason": "Review repair technical retries exhausted", "failure": "pre-intent",
                    "diagnostic_path": str(preintent.paths(contract, repo, identifier)[1]),
                    "evidence_paths": {"retirement": str(marker), "supporting": retirement_evidence},
                    "technical_retries_used": number, "technical_retries_limit": limit}
            continue
        if not phase.artifact_exists(end_path):
            if phase.artifact_exists(decision_path):
                raise ValueError("Repair retry decision has no completed attempt")
            if workflow.guarded_exists(operations, value):
                for name in workflow.guarded_names(operations, value):
                    matched = re.match(re.escape(base) + r"-retry-([1-9][0-9]*)(?:-|\.)", name)
                    if matched and int(matched.group(1)) > number:
                        raise ValueError("Repair retry history has a missing earlier boundary")
            return identifier, number, None
        end, _ = journal.read(end_path)
        if end.get("status") not in {"passed", "failed", "blocked", "interrupted"}:
            raise ValueError("Invalid recorded review repair phase status")
        recorded = phase.finish(project, contract, identifier, status=end["status"],
                                checkpoint_path=end.get("checkpoint_path"))
        if recorded.get("status") != "recorded":
            return identifier, number, {"status": "uncertain", "phase_id": identifier}
        failure = retry.observed_failure(recorded["observation"], operations, identifier, agent_operation=phase.agent_operation)
        if failure is None:
            return identifier, number, None
        actual = recorded["observation"].get("agent")
        actual_id = actual.get("session_id") if isinstance(actual, dict) else recorded["observation"].get("session_id")
        previous_author = previous.get("current_author_agent_id") or previous.get("original_agent_id")
        rotation = value.get("author_rotation", "resume") == "capsule"
        if (not isinstance(actual_id, str) or not actual_id or end.get("agent_id") != actual_id
                or (actual_id == previous_author if rotation else actual_id != previous_author)):
            return identifier, number, {"status": "blocked", "phase_id": identifier,
                    "reason": "Cannot safely retry a repair without its observed author identity", "failure": failure}
        task_path = contract.parent / "tasks" / (identifier + ".json")
        runtime.guard(contract, [task_path, Path(value["repo_paths"][repo])])
        decision = None
        if phase.artifact_exists(decision_path):
            decision, _ = journal.read(decision_path)
            if (not isinstance(decision, dict) or decision.get("schema_version") != 1
                    or decision.get("phase_id") != identifier or decision.get("state_path") != str(previous_path)
                    or decision.get("state_sha256") != state_hash or decision.get("failure") != failure
                    or decision.get("phase_end_sha256") != workflow.guarded_sha(end_path, value)
                    or decision.get("task_sha256") != workflow.guarded_sha(task_path, value)
                    or not isinstance(decision.get("scope"), list)
                    or not set(previous.get("scope", [])) <= set(decision["scope"])
                    or not isinstance(decision.get("source_scope"), list)
                    or not set(previous.get("source_scope", [])) <= set(decision["source_scope"])
                    or decision.get("source") != end.get("repair_source", {}).get("manifest")):
                raise ValueError("Recorded review repair retry decision changed")
            if phase.artifact_exists(next_task):
                continue
        locks = journal.repository_locks.paths([value["repo_paths"][repo]], write=True)
        runtime.guard(contract, [item["path"] for item in locks])
        deadline = journal.autonomous_deadline(str(contract))
        descriptors = journal.acquire_repository_locks(locks, deadline=deadline.isoformat() if deadline is not None else None)
        try:
            try:
                implementation.artifact_helper(project, "--task", task_path, "scope-check")
                scope = workflow.scope_input(previous["scope_path"], value)
                source_scope = workflow.scope_input(previous["source_scope_path"], value)
                workflow.require(set(previous.get("scope", [])) <= set(scope)
                                 and set(previous.get("source_scope", [])) <= set(source_scope),
                                 "Review repair removed part of its approved scope")
                captured = workflow.state.capture(value["repo_paths"][repo], sorted(set(scope) | set(source_scope)),
                    previous.get("excludes", []), workflow.repo_read_excludes(value, repo), policies=workflow.read_policy(value))
                observed = end.get("repair_source", {}).get("manifest")
                workflow.require(isinstance(observed, dict), "Review repair has no end source observation")
                workflow.state.match_source(captured, observed, workflow.repo_read_excludes(value, repo))
                baseline = workflow.event_manifest(value, repo, previous)
                workflow.require(captured.get("repo_path") == baseline.get("repo_path") and captured.get("head") == baseline.get("head"),
                                 "Review repair changed its repository or baseline revision")
                if phase.artifact_exists(decision_path):
                    workflow.require(decision is not None, "Review repair retry decision appeared during inspection")
                    workflow.require(scope == decision["scope"] and source_scope == decision["source_scope"],
                                     "Review repair retry scope changed after its decision")
                    workflow.state.match_source(captured, decision["source"], workflow.repo_read_excludes(value, repo))
            except (ValueError, OSError, KeyError) as error:
                return identifier, number, {"status": "blocked", "phase_id": identifier,
                    "reason": "Review repair source or scope cannot be safely resumed: " + str(error), "failure": failure}
            if number == limit:
                return identifier, number, {"status": "blocked", "phase_id": identifier,
                    "reason": "Review repair technical retries exhausted", "failure": failure,
                    "technical_retries_used": number, "technical_retries_limit": limit}
            decision = {"schema_version": 1, "phase_id": identifier, "state_path": str(previous_path),
                        "state_sha256": state_hash, "phase_end_sha256": workflow.guarded_sha(end_path, value),
                        "task_sha256": workflow.guarded_sha(task_path, value), "failure": failure,
                        "scope": scope, "source_scope": source_scope, "source": captured}
            with workflow.state.open_directory(decision_path.parent, create=True):
                pass
            implementation.publish_once(contract, decision_path, decision)
        finally:
            for descriptor in reversed(descriptors):
                os.close(descriptor)
    raise ValueError("Review repair retry selection failed")


def _advance(project, contract, value, repo, host, executable, verify_models):
    events = workflow.history(contract.parent / repo, value)
    if not events or events[-1][2].get("status") != "needs-fix":
        raise ValueError("Review repair requires a current needs-fix state")
    workflow.validate_history(str(contract), repo)
    previous_path, previous = events[-1][1:]
    base = "auto-repair-" + workflow.guarded_sha(previous_path, value)
    base_plan_path = contract.parent / repo / "author" / base / "repair-plan.json"
    identifier, retry_number, stopped = select_attempt(project, contract, value, repo, previous_path, previous)
    if stopped is not None:
        return stopped
    author_dir = contract.parent / repo / "author" / identifier
    plan_path = author_dir / "repair-plan.json"
    if retry_number and not phase.artifact_exists(plan_path):
        original_plan, _ = journal.read(base_plan_path)
        with workflow.state.open_directory(plan_path.parent, create=True):
            pass
        implementation.publish_once(contract, plan_path, original_plan)
    prior_capsule = (previous.get("current_capsule_path") or previous.get("repair_capsule_path") or previous.get("implementation_capsule_path")
                     if value.get("author_rotation", "resume") == "capsule" else None)
    plan, stopped = prepare_plan(project, contract, value, repo, previous_path, previous, plan_path, prior_capsule)
    if stopped:
        return {**stopped, "phase_id": identifier}
    task_path, evidence, round_dir = prepare_task(project, contract, value, repo, previous, identifier)
    operations = contract.parent / "operations"
    declaration, task = (operations / (identifier + suffix) for suffix in ("-dispatch.json", "-task.json"))
    end = contract.parent / "telemetry" / (identifier + "-end.json")
    runtime.guard(contract, [declaration, task, end])
    if phase.artifact_exists(declaration):
        saved, _ = journal.read(declaration)
        prompt = saved.get("prompt")
        if not isinstance(prompt, str) or not prompt.startswith(response.bound_prompt(value, repo, previous_path, previous,
                                                                                         task_path, prior_capsule)):
            raise ValueError("Recorded repair dispatch does not bind the preceding review")
    else:
        prompt = prompt_for(project, contract, value, repo, previous_path, previous, task_path, identifier, prior_capsule)
    if retry_number:
        prior_id = base if retry_number == 1 else base + "-retry-" + str(retry_number - 1)
        marker, *_ = load("repair_preintent_retry").paths(contract, repo, prior_id)
        runtime.guard(contract, [marker])
        retry_path = marker if phase.artifact_exists(marker) else contract.parent / repo / "author" / prior_id / "retry-decision.json"
        runtime.guard(contract, [retry_path])
        reference = {"path": str(retry_path), "sha256": workflow.guarded_sha(retry_path, value)}
        if prompt.splitlines().count(retry.reference_marker(reference)) != 1:
            raise ValueError("Recorded repair dispatch does not bind its retry decision")
    handoff = workflow.repo_handoffs.repair_reference(value, repo, workflow=workflow, journal=journal)
    if handoff is not None:
        marker = workflow.repo_handoffs.reference_marker(handoff)
        if not phase.artifact_exists(declaration):
            prompt += "Preserve the synchronization described in the original producer handoff.\n" + marker + "\n"
        elif prompt.splitlines().count(marker) != 1:
            raise ValueError("Recorded repair dispatch does not bind the producer handoff")
    author = plan["inputs"]["current_author_agent_id"]
    fields = {"action": "review-fix", "agent_id": author, "round": previous["latest_review_round"],
              "previous_state_path": str(previous_path), "previous_state_sha256": workflow.guarded_sha(previous_path, value)}
    if prior_capsule:
        fields["capsule_path"] = prior_capsule
    session = author if plan["action"] == "resume" else None
    if not phase.artifact_exists(end):
        if not phase.artifact_exists(task):
            if verify_models:
                review.ensure_models(project, contract, host)
            if session:
                verify_resume_role(project, contract, previous, host, author)
            try:
                worker = phase.start(project, contract, identifier, "review-fix", repo, host, executable, prompt,
                                     session_id=session, phase_fields=fields)
            except ValueError:
                marker, *_ = load("repair_preintent_retry").paths(contract, repo, identifier)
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
                        load("repair_preintent_retry").record(contract, value, repo, identifier, previous_path,
                            workflow=workflow, journal=journal, agent=phase.agent_operation)
                    except (ValueError, OSError) as exc:
                        return {"status": "blocked", "phase_id": identifier,
                                "reason": "Repair source could not be reconciled: " + str(exc),
                                "diagnostic_path": str(diagnostic)}
                    return {"status": "running", "phase_id": identifier}
            if verify_models:
                review.ensure_models(project, contract, host)
            if session:
                verify_resume_role(project, contract, previous, host, author)
            try:
                worker = phase.start(project, contract, identifier, "review-fix", repo, host, executable, prompt,
                                     session_id=session, phase_fields=fields)
            except ValueError:
                marker, *_ = load("repair_preintent_retry").paths(contract, repo, identifier)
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
            implementation.artifact_helper(project, "--task", task_path, "scope-check")
        except ValueError as error:
            phase.finish(project, contract, identifier, status="blocked")
            return {"status": "blocked", "phase_id": identifier, "reason": str(error)}
        try:
            phase.agent_operation.require_phase_status(observation, "passed")
            handoff = response.decode(observation["agent"]["result"])
            if handoff["status"] != "done":
                raise ValueError("Author did not report completed repair")
            applied, draft, matrix = handoff_paths(contract, evidence, round_dir, previous, handoff)
            checkpoint = author_dir / "checkpoint.json"
            runtime.guard(contract, [checkpoint])
            checkpoint_value = response.checkpoint(identifier, observation["agent"]["session_id"],
                applied, draft, task_path, matrix, hash_file=journal.file_sha256)
        except (ValueError, KeyError, TypeError, FileNotFoundError):
            outcome = "blocked"
        else:
            implementation.publish_once(contract, checkpoint, checkpoint_value)
            outcome = "passed"
        recorded = phase.finish(project, contract, identifier, status=outcome,
                                checkpoint_path=str(checkpoint) if outcome == "passed" else None)
        if recorded["status"] != "recorded":
            return {"status": recorded["status"], "phase_id": identifier}
        if retry.observed_failure(recorded["observation"], operations, identifier, agent_operation=phase.agent_operation) is not None:
            return _advance(project, contract, value, repo, host, executable, verify_models)
    boundary, _ = journal.read(end)
    recorded = phase.finish(project, contract, identifier, status=boundary["status"],
                            checkpoint_path=boundary.get("checkpoint_path"))
    observation = recorded["observation"]
    if boundary.get("status") != "passed":
        return {"status": "blocked", "phase_id": identifier, "phase_status": boundary.get("status"),
                "reason": (phase.agent_operation.reported_blocker_reason(observation)
                           or "Review repair did not produce a completed handoff"), "observation": observation}
    implementation.artifact_helper(project, "--task", task_path, "scope-check")
    handoff = response.decode(observation["agent"]["result"])
    if handoff["status"] != "done":
        raise ValueError("Passed repair phase lacks a completed handoff")
    applied, draft, matrix = handoff_paths(contract, evidence, round_dir, previous, handoff)
    checkpoint = author_dir / "checkpoint.json"
    runtime.guard(contract, [checkpoint])
    if (boundary.get("checkpoint_path") != str(checkpoint)
            or boundary.get("checkpoint_sha256") != journal.file_sha256(checkpoint)):
        raise ValueError("Review repair checkpoint changed after phase end")
    saved, _ = journal.read(checkpoint)
    if saved != response.checkpoint(identifier, boundary["agent_id"], applied, draft, task_path, matrix,
                                    hash_file=journal.file_sha256):
        raise ValueError("Review repair handoff changed after phase end")
    capsule = evidence / "capsules" / (identifier + ".json")
    runtime.guard(contract, [capsule])
    implementation.artifact_helper(project, "--task", task_path, "capsule", draft,
                                   "--agent-id", boundary["agent_id"], "--out", capsule)
    scope = workflow.scope_input(previous["scope_path"], value)
    source_scope = workflow.scope_input(previous["source_scope_path"], value)
    captured = workflow.state.capture(value["repo_paths"][repo], sorted(set(scope) | set(source_scope)),
                                     previous.get("excludes", []), workflow.repo_read_excludes(value, repo),
                                     policies=workflow.read_policy(value))
    manifest, request_path = author_dir / "source.json", author_dir / "transition-request.json"
    runtime.guard(contract, [manifest, request_path])
    implementation.publish_once(contract, manifest, captured)
    request = {"status": "edited-unverified", "action": "review-fix", "source_manifest": str(manifest),
               "repair_phase_id": identifier, "applied_path": str(applied), "repair_task_path": str(task_path),
               "repair_capsule_path": str(capsule), "repair_plan_path": str(plan_path),
               "repair_matrix_path": str(matrix) if matrix else None, "current_capsule_path": str(capsule)}
    if matrix:
        request["matrix_path"] = str(matrix)
    if prior_capsule:
        request["capsule_handoff"] = {"capsule_path": prior_capsule, "new_agent_id": boundary["agent_id"]}
    implementation.publish_once(contract, request_path, request)
    out = contract.parent / repo / ("state-" + str(len(events) + 1) + ".json")
    review.helper(project, "transition", "--contract", contract, "--repo", repo, "--file", request_path, "--out", out)
    return {"status": "edited-unverified", "phase_id": identifier, "state_path": str(out),
            "capsule_path": str(capsule), "applied_path": str(applied), "technical_retries_used": retry_number}
