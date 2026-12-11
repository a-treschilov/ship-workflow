"""Bind a completed repository review repair to its observed author handoff."""

import importlib.util
from pathlib import Path
import re


def load(name):
    spec = importlib.util.spec_from_file_location("ship_repair_proof_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


base = load("agent_implementation_proof")
agent = base.agent
response = load("agent_repair_result")
capsule_rules = load("capsule_rules")
retry = load("agent_repair_retry")


def retry_lineage(contract_path, value, repo, previous_path, previous, identifier, final_start, final_task, prior_capsule, plan, *, access):
    root = Path(contract_path).parent
    state_hash = access.guarded_sha(previous_path, value)
    prefix = "auto-repair-" + state_hash
    initial = access.event_manifest(value, repo, previous)
    if identifier == prefix or not identifier.startswith("auto-repair-"):
        return [], initial
    matched = re.fullmatch(re.escape(prefix) + r"-retry-([1-9][0-9]*)", identifier)
    access.require(matched is not None, "Review repair retry does not bind the preceding state")
    count = int(matched.group(1))
    access.require(count <= value.get("autonomy", {}).get("technical_retries", 0), "Review repair retry budget exceeded")
    operations = root / "operations"
    expected_source, expected_binding, sealed = initial, None, []
    last_end = access.timestamp(previous["at"])
    for number in range(count):
        prior = prefix if number == 0 else prefix + "-retry-" + str(number)
        start_path, end_path = (root / "telemetry" / (prior + suffix) for suffix in ("-start.json", "-end.json"))
        task_path = root / "tasks" / (prior + ".json")
        prior_dir = root / repo / "author" / prior
        decision_path, plan_path = prior_dir / "retry-decision.json", prior_dir / "repair-plan.json"
        for path in (start_path, end_path, task_path, decision_path, plan_path, operations):
            access.guard_path(path, value)
        start, _ = agent.operation_journal.read(start_path)
        preintent = load("repair_preintent_retry")
        marker, *_ = preintent.paths(contract_path, repo, prior)
        access.guard_path(marker, value)
        with agent.operation_journal.open_directory(operations) as directory:
            retired = agent.operation_journal.exists_at(directory, marker.name)
        if retired:
            retired_paths = preintent.validate(contract_path, value, repo, prior, previous_path, workflow=access,
                journal=agent.operation_journal, agent=agent, live=False)
            decision, _ = agent.operation_journal.read(marker)
            prior_plan, _ = agent.operation_journal.read(plan_path)
            identity = {"run_id": value["run_id"], "workflow": value["workflow"], "repo": repo,
                        "phase_id": prior, "phase": "review-fix", "action": "review-fix",
                        "previous_state_path": str(previous_path), "previous_state_sha256": state_hash,
                        "round": previous["latest_review_round"]}
            before = start.get("repair_source") if isinstance(start, dict) else None
            access.require(isinstance(start, dict) and all(start.get(key) == item for key, item in identity.items())
                and start.get("event") == "phase-start" and start.get("capsule_path") == prior_capsule
                and start.get("agent_id") == (previous.get("current_author_agent_id") or previous.get("original_agent_id"))
                and isinstance(before, dict) and before.get("contract_sha256") == access.guarded_sha(contract_path, value)
                and before.get("review_repair_retry") == expected_binding and isinstance(before.get("manifest"), dict)
                and last_end <= access.timestamp(start["at"]) <= access.timestamp(before["observed_at"])
                <= access.timestamp(final_start["at"]), "Unstarted repair does not bind the reviewed state")
            source = before["manifest"]
            access.state.match_source(source, expected_source, access.repo_read_excludes(value, repo))
            access.require(decision.get("source") == source and isinstance(decision.get("scope"), list)
                and set(previous.get("scope", [])) <= set(decision["scope"])
                and isinstance(decision.get("source_scope"), list)
                and set(previous.get("source_scope", [])) <= set(decision["source_scope"]),
                "Unstarted repair source or scope changed")
            artifact_task, _ = agent.operation_journal.read(task_path)
            normalized = {key: str(access.guarded_resolve(Path(previous[key]).absolute(), value)) for key in
                          ("scope_path", "source_scope_path", "baseline_dir", "review_path")}
            expected_task = {"contract": str(contract_path), "repo": repo, "repo_path": value["repo_paths"][repo],
                "baseline_dir": normalized["baseline_dir"], "touched": normalized["scope_path"], "write_scope": ["**"],
                "evidence_dir": str(prior_dir / "evidence"), "scope_file": normalized["scope_path"],
                "source_scope": normalized["source_scope_path"], "findings": normalized["review_path"],
                "round_dir": str(prior_dir / "round")}
            access.require(artifact_task == expected_task, "Unstarted repair artifact task differs")
            task = agent.load_task(operations, prior, check_live_role=False)
            access.require(task.get("session_id") == (None if prior_capsule else start["agent_id"])
                and task.get("prompt", "").startswith(response.bound_prompt(value, repo, previous_path, previous, task_path, prior_capsule))
                and prior_plan == plan, "Unstarted repair task or budget plan changed")
            if expected_binding is not None:
                access.require(task["prompt"].splitlines().count(retry.reference_marker(expected_binding)) == 1,
                               "Unstarted repair task does not bind its retry decision")
            sealed.extend(load("git_writer_proof").validate_unstarted(contract_path, value, repo, prior, previous, start, access=access))
            expected_source = source
            expected_binding = {"path": str(marker), "sha256": access.guarded_sha(marker, value)}
            last_end = access.timestamp(before["observed_at"])
            sealed.extend(retired_paths)
            continue
        end, _ = agent.operation_journal.read(end_path)
        decision, _ = agent.operation_journal.read(decision_path)
        prior_plan, _ = agent.operation_journal.read(plan_path)
        identity = {"run_id": value["run_id"], "workflow": value["workflow"], "repo": repo,
                    "phase_id": prior, "phase": "review-fix", "action": "review-fix",
                    "previous_state_path": str(previous_path), "previous_state_sha256": state_hash,
                    "round": previous["latest_review_round"]}
        access.require(isinstance(start, dict) and isinstance(end, dict)
            and all(start.get(key) == item and end.get(key) == item for key, item in identity.items())
            and start.get("event") == "phase-start" and end.get("event") == "phase-end"
            and end.get("status") in {"blocked", "failed", "interrupted"}
            and end.get("start_sha256") == access.guarded_sha(start_path, value)
            and start.get("capsule_path") == end.get("capsule_path") == prior_capsule
            and start.get("agent_id") == (previous.get("current_author_agent_id") or previous.get("original_agent_id"))
            and last_end <= access.timestamp(start["at"]) <= access.timestamp(end["at"]) <= access.timestamp(final_start["at"]),
            "Prior review repair is not bound to the reviewed state")
        before, after = start.get("repair_source"), end.get("repair_source")
        access.require(isinstance(before, dict) and isinstance(after, dict)
            and before.get("contract_sha256") == after.get("contract_sha256") == access.guarded_sha(contract_path, value)
            and isinstance(before.get("manifest"), dict) and isinstance(after.get("manifest"), dict)
            and before.get("review_repair_retry") == expected_binding,
            "Prior review repair source observations are invalid")
        observed_before = before["manifest"]
        access.require(isinstance(observed_before.get("files"), dict)
            and all(key in observed_before for key in ("repo_path", "head", "files"))
            and observed_before.get("fingerprint") == access.state.digest(
                {key: observed_before[key] for key in ("repo_path", "head", "files")}),
            "Prior review repair starting source is invalid")
        access.state.match_source(observed_before, expected_source, access.repo_read_excludes(value, repo))
        source = after["manifest"]
        access.require(isinstance(source.get("files"), dict) and all(key in source for key in ("repo_path", "head", "files"))
            and source.get("fingerprint") == access.state.digest({key: source[key] for key in ("repo_path", "head", "files")})
            and source["repo_path"] == initial["repo_path"] and source["head"] == initial["head"]
            and access.timestamp(start["at"]) <= access.timestamp(before["observed_at"]) <= access.timestamp(end["at"])
            <= access.timestamp(after["observed_at"]) <= access.timestamp(final_start["at"]),
            "Prior review repair partial source is invalid")
        operation_paths = access.agent_operation_seals(str(contract_path), value, end)
        access.require(bool(operation_paths), "Prior review repair lacks operation evidence")
        artifact_task, _ = agent.operation_journal.read(task_path)
        normalized = {key: str(access.guarded_resolve(Path(previous[key]).absolute(), value)) for key in
                      ("scope_path", "source_scope_path", "baseline_dir", "review_path")}
        expected_task = {"contract": str(contract_path), "repo": repo, "repo_path": value["repo_paths"][repo],
                         "baseline_dir": normalized["baseline_dir"], "touched": normalized["scope_path"], "write_scope": ["**"],
                         "evidence_dir": str(prior_dir / "evidence"), "scope_file": normalized["scope_path"],
                         "source_scope": normalized["source_scope_path"], "findings": normalized["review_path"],
                         "round_dir": str(prior_dir / "round")}
        access.require(artifact_task == expected_task, "Prior repair artifact task differs from the reviewed state")
        task = agent.load_task(operations, prior, check_live_role=False)
        declaration, _ = agent.operation_journal.read(operations / (prior + "-dispatch.json"))
        agent.validate_dispatch(task, declaration, start)
        access.require(task.get("session_id") == (None if prior_capsule else start["agent_id"])
            and task.get("prompt", "").startswith(response.bound_prompt(value, repo, previous_path, previous, task_path, prior_capsule))
            and prior_plan == plan, "Prior repair task or budget plan changed")
        if expected_binding is not None:
            access.require(task["prompt"].splitlines().count(retry.reference_marker(expected_binding)) == 1,
                           "Prior repair task does not bind its retry decision")
        observed = agent.inspect(operations, prior, recorded_end=end)
        actual_agent = observed.get("agent")
        actual_id = actual_agent.get("session_id") if isinstance(actual_agent, dict) else observed.get("session_id")
        predecessor = previous.get("current_author_agent_id") or previous.get("original_agent_id")
        access.require(isinstance(actual_id, str) and actual_id and actual_id == end.get("agent_id")
                       and (actual_id != predecessor if prior_capsule else actual_id == predecessor),
                       "Prior repair phase does not bind the observed author")
        failure = retry.observed_failure(observed, operations, prior, agent_operation=agent)
        declared = (list(decision.get("scope", [])) + list(decision.get("source_scope", []))
                    if isinstance(decision, dict) and isinstance(decision.get("scope"), list)
                    and isinstance(decision.get("source_scope"), list) else [])
        if previous.get("git_worktree_inventory_path") is not None:
            declared += list(initial["files"])
        access.require(failure is not None and isinstance(decision, dict) and decision.get("schema_version") == 1
            and decision.get("phase_id") == prior and decision.get("state_path") == str(previous_path)
            and decision.get("state_sha256") == state_hash and decision.get("failure") == failure
            and decision.get("phase_end_sha256") == access.guarded_sha(end_path, value)
            and decision.get("task_sha256") == access.guarded_sha(task_path, value)
            and isinstance(decision.get("scope"), list) and set(previous.get("scope", [])) <= set(decision["scope"])
            and isinstance(decision.get("source_scope"), list) and set(previous.get("source_scope", [])) <= set(decision["source_scope"])
            and all(access.in_scope(path, declared,
                                    access.state.PathNames(initial["repo_path"], access.repo_read_excludes(value, repo)))
                    for path in source["files"])
            and decision.get("source") == source, "Invalid review repair technical retry decision")
        expected_source = source
        if start.get("writer_git_source") is not None or end.get("writer_git_source") is not None or end.get("writer_git_result") is not None:
            sealed.extend(load("git_writer_proof").validate(contract_path, value, repo, prior, previous, start, end, source, access=access))
        expected_binding = {"path": str(decision_path), "sha256": access.guarded_sha(decision_path, value)}
        last_end = access.timestamp(after["observed_at"])
        sealed.extend((str(start_path), str(end_path), str(task_path), str(decision_path), str(plan_path), *operation_paths))
    access.require(final_start.get("repair_source", {}).get("review_repair_retry") == expected_binding
                   and final_task["prompt"].splitlines().count(retry.reference_marker(expected_binding)) == 1
                   and last_end <= access.timestamp(final_start["at"]), "Review repair does not bind its retry lineage")
    return sealed, expected_source


def validate(contract_path, value, repo, previous_path, previous, request, final, *, access):
    identifier = request.get("repair_phase_id")
    access.require(isinstance(identifier, str) and re.fullmatch(r"[A-Za-z0-9_-]+", identifier),
                   "Invalid bound review repair phase ID")
    root = Path(contract_path).parent
    task_path = root / "tasks" / (identifier + ".json")
    author_dir = root / repo / "author" / identifier
    evidence_dir, round_dir = author_dir / "evidence", author_dir / "round"
    capsule = evidence_dir / "capsules" / (identifier + ".json")
    intent = capsule.with_name(identifier + ".intent.json")
    manifest_path = capsule.with_name(identifier + ".manifest.json")
    checkpoint_path = author_dir / "checkpoint.json"
    plan_path = author_dir / "repair-plan.json"
    start_path = root / "telemetry" / (identifier + "-start.json")
    end_path = root / "telemetry" / (identifier + "-end.json")

    def local_read(path):
        access.guard_path(path, value)
        return agent.operation_journal.read(Path(path))[0]

    def local_sha(path):
        access.guard_path(path, value)
        return agent.operation_journal.file_sha256(Path(path))

    access.require(request.get("repair_task_path") == str(task_path)
                   and request.get("repair_capsule_path") == str(capsule)
                   and request.get("current_capsule_path", str(capsule)) == str(capsule)
                   and request.get("repair_plan_path") == str(plan_path),
                   "Review repair task, capsule or plan path mismatch")
    start, end = local_read(start_path), local_read(end_path)
    identity = {"run_id": value["run_id"], "workflow": value["workflow"], "repo": repo, "phase_id": identifier,
                "phase": "review-fix", "action": "review-fix"}
    current_author = previous.get("current_author_agent_id") or previous.get("original_agent_id")
    handoff = request.get("capsule_handoff")
    author = handoff.get("new_agent_id") if isinstance(handoff, dict) else current_author
    prior_capsule = handoff.get("capsule_path") if isinstance(handoff, dict) else None
    access.require(previous.get("status") == "needs-fix" and isinstance(start, dict) and isinstance(end, dict)
                   and all(start.get(key) == item and end.get(key) == item for key, item in identity.items())
                   and start.get("event") == "phase-start" and end.get("event") == "phase-end"
                   and end.get("status") == "passed" and end.get("start_sha256") == local_sha(start_path)
                   and start.get("agent_id") == current_author and end.get("agent_id") == author
                   and isinstance(author, str) and bool(author.strip()) and start.get("slice_id") is None
                   and end.get("slice_id") is None and start.get("capsule_path") == prior_capsule
                   and end.get("capsule_path") == prior_capsule
                   and start.get("previous_state_path") == end.get("previous_state_path") == str(previous_path)
                   and start.get("previous_state_sha256") == end.get("previous_state_sha256") == access.guarded_sha(previous_path, value)
                   and start.get("round") == end.get("round") == previous.get("latest_review_round")
                   and end.get("checkpoint_path") == str(checkpoint_path)
                   and end.get("checkpoint_sha256") == local_sha(checkpoint_path),
                   "Review repair phase or author binding mismatch")
    access.require(access.timestamp(previous["at"]) <= access.timestamp(start["at"]) <= access.timestamp(end["at"])
                   and (not request.get("at") or access.timestamp(end["at"]) <= access.timestamp(request["at"])),
                   "Review repair phase is outside the previous-state boundary")
    observed = start.get("repair_source")
    access.require(isinstance(observed, dict) and observed.get("contract_sha256") == access.guarded_sha(contract_path, value)
                   and isinstance(observed.get("manifest"), dict), "Review repair source observation is missing")
    observed_manifest = observed["manifest"]
    access.require(isinstance(observed_manifest.get("files"), dict)
                   and all(key in observed_manifest for key in ("repo_path", "head", "files"))
                   and observed_manifest.get("fingerprint") == access.state.digest(
                       {key: observed_manifest[key] for key in ("repo_path", "head", "files")})
                   and access.timestamp(start["at"]) <= access.timestamp(observed.get("observed_at")) <= access.timestamp(end["at"]),
                   "Review repair source observation is invalid")
    operation_paths = access.agent_operation_seals(str(contract_path), value, end)
    access.require(bool(operation_paths), "Review repair lacks operation evidence")
    operations = root / "operations"
    raw = local_read(operations / (identifier + "-task.json"))
    access.require(isinstance(raw, dict) and isinstance(raw.get("locks"), list), "Invalid recorded repair task")
    guarded = [operations, Path("/tmp"), value["repo_paths"][repo], raw.get("cwd"), raw.get("role_snapshot_path"),
               raw.get("phase_start_path"), *(operations / (identifier + suffix) for suffix in
               (".lock", "-dispatch.json", "-task.json", "-role.json", "-intent.json", "-result.json",
                "-process.json", "-process-end.json", "-stdout", "-stderr"))]
    for lock in raw["locks"]:
        access.require(isinstance(lock, dict) and isinstance(lock.get("path"), str), "Invalid repair lock")
        guarded.append(lock["path"])
    prior_role_paths = []
    original = None
    if not prior_capsule:
        original_id = previous.get("implementation_phase_id")
        access.require(isinstance(original_id, str) and re.fullmatch(r"[A-Za-z0-9_-]+", original_id)
                       and original_id != identifier and previous.get("original_agent_id") == current_author,
                       "Resumed repair lacks the original bound author session")
        original_path = operations / (original_id + "-task.json")
        original = local_read(original_path)
        access.require(isinstance(original, dict) and isinstance(original.get("locks"), list),
                       "Invalid original author task")
        guarded.extend([original_path, original.get("cwd"), original.get("role_snapshot_path"),
                        original.get("phase_start_path")])
        for lock in original["locks"]:
            access.require(isinstance(lock, dict) and isinstance(lock.get("path"), str), "Invalid original author lock")
            guarded.append(lock["path"])
        prior_role_paths.append(str(original_path))
    for path in guarded:
        access.require(isinstance(path, (str, Path)) and Path(path).is_absolute(), "Invalid recorded repair path")
        access.guard_path(path, value)
    task = agent.load_task(operations, identifier, check_live_role=False)
    declaration, _ = agent.operation_journal.read(operations / (identifier + "-dispatch.json"))
    agent.validate_dispatch(task, declaration, start)
    access.require(task.get("session_id") == (None if prior_capsule else current_author),
                   "Repair dispatch does not match the authorized author rotation")
    if original is not None:
        access.require(isinstance(original, dict) and original.get("role") == "implementer"
                       and original.get("host") == task.get("host")
                       and original.get("role_sha256") == task.get("role_sha256"),
                       "Resumed repair role differs from the original author session")
    access.require(task["prompt"].startswith(response.bound_prompt(value, repo, previous_path, previous, task_path, prior_capsule)),
                   "Repair task does not bind the preceding review")
    observation = agent.inspect(operations, identifier, recorded_end=end)
    access.require(observation.get("status") in {"result", "recovered-result"}, "Repair response is unavailable")
    actual = observation["agent"]
    access.require(actual.get("status") == "completed" and actual.get("session_id") == author,
                   "Repair response identity mismatch")
    result = response.decode(actual["result"])
    access.require(result.get("status") == "done" and result.get("applied") == request.get("applied_path"),
                   "Applied findings differ from the recorded author handoff")
    applied, draft = Path(result["applied"]), Path(result["capsule"])
    expected_applied = round_dir / ("round-" + str(previous["latest_review_round"]) + "-applied.json")
    access.require(applied == expected_applied and draft.is_relative_to(evidence_dir) and ".." not in draft.parts,
                   "Repair handoff paths must remain in their assigned directories")
    matrix = Path(result["matrix"]) if result.get("matrix") is not None else None
    access.require((matrix is None and request.get("repair_matrix_path") is None)
                   or (matrix is not None and matrix.parent == evidence_dir / "matrix" and matrix.suffix == ".json"
                       and request.get("repair_matrix_path") == str(matrix) and request.get("matrix_path") == str(matrix)),
                   "Repair matrix differs from the author handoff")
    checkpoint = local_read(checkpoint_path)
    access.require(checkpoint == response.checkpoint(identifier, author, applied, draft, task_path, matrix,
                                                       hash_file=local_sha),
                   "Repair checkpoint differs from the author handoff")
    artifact_task = local_read(task_path)
    normalized = {key: str(access.guarded_resolve(Path(previous[key]).absolute(), value)) for key in
                  ("scope_path", "source_scope_path", "baseline_dir", "review_path")}
    expected_task = {"contract": str(contract_path), "repo": repo, "repo_path": value["repo_paths"][repo],
                     "baseline_dir": normalized["baseline_dir"], "touched": normalized["scope_path"],
                     "write_scope": ["**"], "evidence_dir": str(evidence_dir), "scope_file": normalized["scope_path"],
                     "source_scope": normalized["source_scope_path"], "findings": normalized["review_path"],
                     "round_dir": str(round_dir)}
    access.require(artifact_task == expected_task, "Repair artifact task does not match the reviewed state")
    plan = local_read(plan_path)
    access.require(isinstance(plan, dict) and plan.get("status") == "ready"
                   and plan.get("role") == "implementer" and isinstance(plan.get("inputs"), dict)
                   and isinstance(plan.get("budget"), dict) and plan["budget"].get("exhausted") is False
                   and plan["budget"].get("source_matches_state") is True
                   and plan["budget"].get("state_sha256") == access.guarded_sha(previous_path, value)
                   and plan.get("action") == ("spawn" if prior_capsule else "resume")
                   and plan.get("inputs", {}).get("state_sha256") == access.guarded_sha(previous_path, value)
                   and plan.get("inputs", {}).get("current_author_agent_id") == current_author
                   and access.guarded_resolve(plan["inputs"].get("state", ""), value)
                       == access.guarded_resolve(previous_path, value)
                   and access.guarded_resolve(plan["inputs"].get("review", ""), value)
                       == access.guarded_resolve(previous["review_path"], value)
                   and plan["inputs"].get("review_round") == previous.get("latest_review_round")
                   and (not prior_capsule or plan.get("inputs", {}).get("capsule") == prior_capsule),
                   "Repair plan does not bind the budget and preceding author")
    prior_attempts, expected_source = retry_lineage(contract_path, value, repo, previous_path, previous,
        identifier, start, task, prior_capsule, plan, access=access)
    access.state.match_source(observed["manifest"], expected_source, access.repo_read_excludes(value, repo))
    draft_value, capsule_value, intent_value = local_read(draft), local_read(capsule), local_read(intent)
    capsule_rules.validate(draft_value, require=access.require)
    manifest = access.state.checked_manifest(manifest_path, loader=local_read)
    expected_intent = {"schema_version": 1, "run_id": value["run_id"], "repo": repo, "target": str(capsule),
                       "written_by": author, "source_fingerprint": manifest["fingerprint"], "draft": draft_value}
    expected_capsule = {**draft_value, "schema_version": 2, "run_id": value["run_id"], "repo": repo,
                        "written_by": author, "source_fingerprint": manifest["fingerprint"],
                        "manifest_path": str(manifest_path)}
    access.require(intent_value == expected_intent and capsule_value == expected_capsule,
                   "Repair capsule does not match the observed author and draft")
    access.state.match_source(manifest, final, access.repo_read_excludes(value, repo))
    writer_seals = (load("git_writer_proof").validate(contract_path, value, repo, identifier, previous, start, end, final, access=access)
                    if start.get("writer_git_source") is not None or end.get("writer_git_source") is not None
                    or end.get("writer_git_result") is not None else [])
    return [str(start_path), str(end_path), str(task_path), str(plan_path), str(checkpoint_path), str(applied),
            str(draft), str(capsule), str(intent), str(manifest_path), *([str(matrix)] if matrix else []),
            *prior_role_paths, *prior_attempts, *operation_paths, *writer_seals]
