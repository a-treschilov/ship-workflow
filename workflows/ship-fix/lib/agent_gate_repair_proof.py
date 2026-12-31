"""Bind check and plan-gap repairs to their observed author and evidence."""

import importlib.util
import json
from pathlib import Path
import re


def load(name):
    spec = importlib.util.spec_from_file_location("ship_gate_repair_proof_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


base = load("agent_implementation_proof")
agent = base.agent
response = load("agent_repair_result")
capsule_rules = load("capsule_rules")
check_paths = load("check_paths")
assessment_result = load("agent_assessment_result")


def pre_review_checks(root, contract_path, value, repo, previous_path, previous, identifier, *, access, local_read, local_sha):
    """Revalidate the journaled check runner without observing historical source anew."""
    operations = root / "operations"
    names = ("-gate-task.json", "-intent.json", "-result.json", "-process.json", "-process-end.json", "-stdout", "-stderr", ".lock")
    paths = [operations / (identifier + suffix) for suffix in names]
    for path in paths:
        access.guard_path(path, value)
    task = local_read(paths[0])
    journal = agent.operation_journal
    observed = journal.inspect(operations, identifier)
    access.require(isinstance(task, dict) and task.get("schema_version") == 1 and task.get("id") == identifier
                   and task.get("contract_path") == str(contract_path)
                   and task.get("contract_sha256") == access.guarded_sha(contract_path, value)
                   and task.get("state_path") == str(previous_path)
                   and task.get("state_sha256") == access.guarded_sha(previous_path, value),
                   "Pre-review task does not bind the predecessor")
    out_dir = root / "pre-review" / repo / identifier
    argv = task.get("argv")
    expected_tail = ["-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run_checks.py", "checks",
                     "--contract", str(contract_path), "--repo", repo, "--scope", previous["scope_path"],
                     "--out-dir", str(out_dir), "--group", "pre_review_checks"]
    if any(item.get("kind") == "static" for item in value["pre_review_checks"][repo]):
        expected_tail += ["--empirical-only"]
    delivery_paths = []
    if value.get("deliverables", {}).get(repo):
        selection_dir = root / "deliverables" / repo / ("auto-" + access.guarded_sha(previous_path, value))
        selection_path = selection_dir / "selection.json"
        access.guard_path(selection_path, value)
        selection = local_read(selection_path)
        manifest_path = Path(selection.get("manifest_path", "")) if isinstance(selection, dict) else Path()
        if manifest_path.name == "manifest.json" and manifest_path.parent.parent == selection_dir:
            access.guard_path(manifest_path, value)
        access.require(isinstance(selection, dict) and selection.get("schema_version") == 1
                       and selection.get("state_sha256") == access.guarded_sha(previous_path, value)
                       and manifest_path.name == "manifest.json" and manifest_path.parent.parent == selection_dir
                       and re.fullmatch(r"snapshot-[0-9a-f]{32}", manifest_path.parent.name)
                       and local_sha(manifest_path) == selection.get("manifest_sha256"),
                       "Pre-review deliverable selection changed")
        expected_tail += ["--deliverable-manifest", str(manifest_path)]
        delivery_paths = [selection_path, manifest_path]
    elif previous.get("deliverable_manifest_path"):
        expected_tail += ["--deliverable-manifest", previous["deliverable_manifest_path"]]
    expected_tail += ["--format", "json"]
    access.require(isinstance(argv, list) and len(argv) > 1 and isinstance(argv[0], str)
                   and Path(argv[0]).is_absolute() and argv[1:] == expected_tail
                   and isinstance(task.get("cwd"), str) and Path(task["cwd"]).is_absolute(),
                   "Pre-review task command mismatch")
    locks = journal.repository_locks.paths([value["repo_paths"][repo]], write=True)
    access.require(task.get("locks") == locks, "Pre-review repository lock mismatch")
    intent = observed.get("intent", {})
    access.require(intent.get("argv") == argv and intent.get("cwd") == task["cwd"]
                   and intent.get("stdin_sha256") is None and intent.get("locks") == locks
                   and intent.get("policy_contract") == str(contract_path), "Pre-review operation mismatch")
    seals = [paths[0], paths[1], paths[5], paths[6], *delivery_paths]
    if observed.get("status") == "finished":
        access.require(observed.get("result", {}).get("exit_code") == 1, "Pre-review runner did not fail")
        seals.append(paths[2])
    else:
        process = observed.get("process", {})
        access.require(observed.get("status") == "uncertain" and process.get("status") == "exited"
                       and local_sha(paths[5]) == process.get("stdout_sha256")
                       and local_sha(paths[6]) == process.get("stderr_sha256"),
                       "Pre-review operation has no sealed output")
        seals.extend(paths[3:5])
    with journal.open_regular(paths[5]) as handle:
        summary = json.load(handle)
    repos = summary.get("repos") if isinstance(summary, dict) else None
    entry = repos.get(repo) if isinstance(repos, dict) else None
    checks = entry.get("checks") if isinstance(entry, dict) else None
    declared = {item["id"] for item in value["pre_review_checks"][repo]}
    access.require(isinstance(summary, dict) and summary.get("command") == "checks"
                   and summary.get("status") == "failed" and summary.get("exit_code") == 1
                   and isinstance(repos, dict) and set(repos) == {repo}
                   and isinstance(entry, dict) and entry.get("group") == "pre_review_checks" and isinstance(checks, dict)
                   and set(checks) == declared, "Invalid pre-review check results")
    return checks, [str(path) for path in seals]


def gate_failure_inputs(contract_path, value, repo, previous_path, previous, request, start, plan, current, prior_capsule,
                        state_hash, pre_review, root, local_read, local_sha, access):
    gate_id = ("auto-pre-review-" if pre_review else "auto-gates-") + state_hash
    retry_paths = []
    if isinstance(plan, dict) and isinstance(plan.get("gate_phase_id"), str):
        match = re.fullmatch(re.escape(gate_id) + r"-retry-([1-9][0-9]*)", plan["gate_phase_id"])
        if match:
            count = int(match.group(1))
            access.require(count <= value.get("autonomy", {}).get("technical_retries", 0),
                           "Check retry budget exceeded")
            retry = load("preflight_preintent_retry" if pre_review else "gate_preintent_retry")
            for number in range(count):
                prior = gate_id if number == 0 else gate_id + "-retry-" + str(number)
                retry_paths += retry.validate(contract_path, value, repo, prior, state_hash,
                    workflow=access, journal=agent.operation_journal, live=False)
            gate_id = plan["gate_phase_id"]
    gate_start_path, gate_end_path = (root / "telemetry" / (gate_id + suffix) for suffix in ("-start.json", "-end.json"))
    gate_start, gate_end = local_read(gate_start_path), local_read(gate_end_path)
    gate_identity = {"run_id": value["run_id"], "workflow": value["workflow"], "repo": repo,
                     "phase_id": gate_id, "phase": "pre-review" if pre_review else "gates"}
    access.require(isinstance(gate_start, dict) and isinstance(gate_end, dict)
                   and all(gate_start.get(key) == item and gate_end.get(key) == item for key, item in gate_identity.items())
                   and gate_start.get("event") == "phase-start" and gate_end.get("event") == "phase-end"
                   and gate_end.get("status") == "failed" and gate_end.get("start_sha256") == local_sha(gate_start_path)
                   and access.timestamp(previous["at"]) <= access.timestamp(gate_start["at"])
                   <= access.timestamp(gate_end["at"]) <= access.timestamp(start["at"]),
                   "Gate failure phase does not bind the reviewed state")
    runner_paths = []
    if pre_review:
        checks, runner_paths = pre_review_checks(root, contract_path, value, repo, previous_path, previous, gate_id,
                                                access=access, local_read=local_read, local_sha=local_sha)
    else:
        checks = gate_end.get("gate_results")
    access.require(isinstance(checks, dict), "Gate phase lacks per-check results")
    failed_ids = sorted(key for key, item in checks.items() if isinstance(item, dict) and item.get("status") == "failed")
    declared = {item["id"] for item in value["pre_review_checks" if pre_review else "required_gates"][repo]}
    access.require(failed_ids and set(failed_ids) <= declared, "Gate phase has no declared failed checks")
    gate_dir = root / ("pre-review" if pre_review else "gates") / repo / gate_id
    failures = [{"id": check_id, "path": str(check_paths.artifact(gate_dir, check_id, "-record.json")),
                 "sha256": local_sha(check_paths.artifact(gate_dir, check_id, "-record.json"))} for check_id in failed_ids]
    budget = plan.get("budget") if isinstance(plan, dict) else None
    access.require(isinstance(plan, dict) and plan.get("schema_version") == 1 and plan.get("state_path") == str(previous_path)
                   and plan.get("state_sha256") == state_hash and plan.get("gate_phase_id") == gate_id
                   and plan.get("failures") == failures and plan.get("current_author") == current
                   and plan.get("prior_capsule") == prior_capsule and isinstance(budget, dict)
                   and budget.get("state_sha256") == state_hash and budget.get("source_matches_state") is True
                   and isinstance(budget.get("gate_fix_budget"), dict)
                   and budget["gate_fix_budget"].get("remaining_attempts", 0) > 0
                   and request.get("gate_failure_path") == failures[0]["path"],
                   "Gate repair plan does not bind the budget and failed checks")
    failure_paths = []
    for item in failures:
        if pre_review:
            check = checks[item["id"]]
            record = local_read(item["path"])
            access.require(check.get("selected") is True and type(check.get("exit_code")) is int
                           and check["exit_code"] != 0 and record.get("exit_code") == check["exit_code"]
                           and check.get("evidence") == {"path": item["path"], "sha256": item["sha256"]},
                           "Pre-review failure does not match the recorded check result")
        record = local_read(item["path"])
        hashes = record.get("artifact_hashes") if isinstance(record, dict) else None
        access.require(isinstance(hashes, dict), "Gate failure lacks artifact seals")
        for artifact, digest in hashes.items():
            access.guard_path(artifact, value)
            access.require(local_sha(artifact) == digest, "Gate failure artifact changed")
        failure_paths += access.gate_failure_proof(value, repo, item["path"], previous,
                                                   historical_seals={**hashes, item["path"]: item["sha256"]})
    return failures, failure_paths, runner_paths, [str(gate_start_path), str(gate_end_path), *retry_paths]


def retry_binding_matches(actual, expected, legacy_predecessor):
    """Accept omitted source bindings only after a verified older retirement marker."""
    return actual == expected or (legacy_predecessor and actual is None)


def retired_author_lineage(contract_path, value, repo, previous_path, previous, identifier, start, task, plan,
                           prior_capsule, failures, is_gap, *, access):
    root = Path(contract_path).parent
    state_hash = access.guarded_sha(previous_path, value)
    kind = "plan-gap" if is_gap else "gate-fix"
    base_id = ("auto-plan-gap-" if is_gap else "auto-gate-repair-") + state_hash
    if identifier == base_id or not identifier.startswith(base_id + "-retry-"):
        return [], access.event_manifest(value, repo, previous)
    match = re.fullmatch(re.escape(base_id) + r"-retry-([1-9][0-9]*)", identifier)
    access.require(match is not None, "Invalid gate author retry identifier")
    count = int(match.group(1))
    access.require(count <= value.get("autonomy", {}).get("technical_retries", 0), "Gate author retry budget exceeded")
    preintent = load("gate_author_preintent")
    marker_util = load("agent_repair_retry")
    operations = root / "operations"
    initial = access.event_manifest(value, repo, previous)
    current = previous.get("current_author_agent_id") or previous.get("original_agent_id")
    sealed, previous_reference, expected_source = [], None, initial
    legacy_predecessor = False
    last_at = access.timestamp(previous["at"])
    for number in range(count):
        prior = base_id if number == 0 else base_id + "-retry-" + str(number)
        candidate, *_ = preintent.paths(contract_path, repo, prior, kind)
        access.guard_path(candidate, value)
        with agent.operation_journal.open_directory(operations) as directory:
            retired = agent.operation_journal.exists_at(directory, candidate.name)
        if not retired:
            start_path = root / "telemetry" / (prior + "-start.json")
            end_path = root / "telemetry" / (prior + "-end.json")
            task_path = root / "tasks" / (prior + ".json")
            prior_dir = root / repo / "author" / prior
            decision_path = prior_dir / "retry-decision.json"
            plan_path = prior_dir / ("plan-gap-plan.json" if is_gap else "gate-repair-plan.json")
            for path in (start_path, end_path, task_path, decision_path, plan_path):
                access.guard_path(path, value)
            prior_start, _ = agent.operation_journal.read(start_path)
            end, _ = agent.operation_journal.read(end_path)
            decision, _ = agent.operation_journal.read(decision_path)
            prior_plan, _ = agent.operation_journal.read(plan_path)
            identity = {"run_id": value["run_id"], "workflow": value["workflow"], "repo": repo,
                        "phase_id": prior, "phase": "review-fix" if is_gap else "gate-fix", "action": kind,
                        "previous_state_path": str(previous_path), "previous_state_sha256": state_hash}
            access.require(isinstance(prior_start, dict) and isinstance(end, dict)
                and all(prior_start.get(key) == item and end.get(key) == item for key, item in identity.items())
                and prior_start.get("event") == "phase-start" and end.get("event") == "phase-end"
                and end.get("status") in {"blocked", "failed", "interrupted"}
                and end.get("start_sha256") == access.guarded_sha(start_path, value)
                and prior_start.get("agent_id") == current
                and prior_start.get("capsule_path") == end.get("capsule_path") == prior_capsule
                and (prior_start.get("round") == end.get("round") == previous.get("latest_review_round", 0) if is_gap else
                     prior_start.get("attempt") == end.get("attempt") == previous.get("gate_fix_count", 0) + 1)
                and last_at <= access.timestamp(prior_start["at"]) <= access.timestamp(end["at"]) <= access.timestamp(start["at"]),
                "Prior gate author does not bind its state and budget")
            before, after = prior_start.get("repair_source"), end.get("repair_source")
            access.require(isinstance(before, dict) and isinstance(after, dict)
                and before.get("contract_sha256") == after.get("contract_sha256") == access.guarded_sha(contract_path, value)
                and retry_binding_matches(before.get("review_repair_retry"), previous_reference, legacy_predecessor)
                and isinstance(before.get("manifest"), dict) and isinstance(after.get("manifest"), dict),
                "Prior gate author source observation is invalid")
            access.state.match_source(before["manifest"], expected_source, access.repo_read_excludes(value, repo))
            source = after["manifest"]
            access.require(isinstance(source.get("files"), dict) and source.get("repo_path") == initial["repo_path"]
                and source.get("head") == initial["head"] and source.get("fingerprint") == access.state.digest(
                    {key: source[key] for key in ("repo_path", "head", "files")})
                and access.timestamp(prior_start["at"]) <= access.timestamp(before["observed_at"]) <= access.timestamp(end["at"])
                <= access.timestamp(after["observed_at"]) <= access.timestamp(start["at"]),
                "Prior gate author partial source is invalid")
            operation_paths = access.agent_operation_seals(str(contract_path), value, end)
            access.require(bool(operation_paths), "Prior gate author lacks operation evidence")
            artifact, _ = agent.operation_journal.read(task_path)
            normalized = {key: str(access.guarded_resolve(Path(previous[key]).absolute(), value)) for key in
                          ("scope_path", "source_scope_path", "baseline_dir")}
            expected = {"contract": str(contract_path), "repo": repo, "repo_path": value["repo_paths"][repo],
                "baseline_dir": normalized["baseline_dir"], "touched": normalized["scope_path"], "write_scope": ["**"],
                "evidence_dir": str(prior_dir / "evidence"), "scope_file": normalized["scope_path"],
                "source_scope": normalized["source_scope_path"]}
            access.require(artifact == expected, "Prior gate author artifact task changed")
            prior_task = agent.load_task(operations, prior, check_live_role=False)
            declaration, _ = agent.operation_journal.read(operations / (prior + "-dispatch.json"))
            agent.validate_dispatch(prior_task, declaration, prior_start)
            prefix = (response.bound_gap_prompt(value, repo, previous_path, previous, task_path, prior_capsule,
                                               plan["assessment_path"], plan["criterion_ids"]) if is_gap else
                      response.bound_gate_prompt(value, repo, previous_path, previous, task_path, prior_capsule, failures))
            access.require(prior_task.get("session_id") == (None if prior_capsule else current)
                and prior_task.get("host") == task.get("host") and prior_task.get("role_sha256") == task.get("role_sha256")
                and prior_task.get("prompt", "").startswith(prefix) and prior_plan == plan,
                "Prior gate author role, task or budget changed")
            if previous_reference is not None:
                access.require(prior_task["prompt"].splitlines().count(marker_util.reference_marker(previous_reference)) == 1,
                               "Prior gate author lacks its predecessor")
            observed = agent.inspect(operations, prior, recorded_end=end)
            actual = observed.get("agent")
            actual_id = actual.get("session_id") if isinstance(actual, dict) else observed.get("session_id")
            failure = marker_util.observed_failure(observed, operations, prior, agent_operation=agent)
            access.require(isinstance(actual_id, str) and actual_id and actual_id == end.get("agent_id")
                and (actual_id != current if prior_capsule else actual_id == current) and failure is not None
                and isinstance(decision, dict) and decision.get("schema_version") == 1
                and decision.get("phase_id") == prior and decision.get("state_path") == str(previous_path)
                and decision.get("state_sha256") == state_hash and decision.get("failure") == failure
                and decision.get("phase_end_sha256") == access.guarded_sha(end_path, value)
                and decision.get("task_sha256") == access.guarded_sha(task_path, value)
                and isinstance(decision.get("scope"), list) and set(previous.get("scope", [])) <= set(decision["scope"])
                and isinstance(decision.get("source_scope"), list)
                and set(previous.get("source_scope", [])) <= set(decision["source_scope"])
                and decision.get("source") == source, "Invalid gate author technical retry decision")
            declared = list(decision["scope"]) + list(decision["source_scope"])
            if previous.get("git_worktree_inventory_path") is not None:
                declared += list(initial["files"])
            names = access.state.PathNames(initial["repo_path"], access.repo_read_excludes(value, repo))
            access.require(all(access.in_scope(path, declared, names) for path in source["files"]),
                           "Prior gate author source exceeds its scope")
            if prior_start.get("writer_git_source") is not None or end.get("writer_git_source") is not None or end.get("writer_git_result") is not None:
                sealed.extend(load("git_writer_proof").validate(contract_path, value, repo, prior, previous, prior_start, end, source, access=access))
            expected_source = source
            previous_reference = {"path": str(decision_path), "sha256": access.guarded_sha(decision_path, value)}
            legacy_predecessor = False
            last_at = access.timestamp(after["observed_at"])
            sealed.extend((str(start_path), str(end_path), str(task_path), str(decision_path), str(plan_path), *operation_paths))
            continue
        paths = preintent.validate(contract_path, value, repo, prior, previous_path, kind, workflow=access,
                                   journal=agent.operation_journal, agent=agent, live=False)
        marker, _, _, _, _, start_path, artifact_path, _, plan_path = preintent.paths(contract_path, repo, prior, kind)
        retired, _ = agent.operation_journal.read(marker)
        prior_start, _ = agent.operation_journal.read(start_path)
        prior_plan, _ = agent.operation_journal.read(plan_path)
        identity = {"run_id": value["run_id"], "workflow": value["workflow"], "repo": repo, "phase_id": prior,
                    "phase": "review-fix" if is_gap else "gate-fix", "action": kind}
        access.require(isinstance(prior_start, dict) and all(prior_start.get(key) == item for key, item in identity.items())
            and prior_start.get("event") == "phase-start" and prior_start.get("agent_id") == current
            and prior_start.get("capsule_path") == prior_capsule
            and (prior_start.get("round") == previous.get("latest_review_round", 0) if is_gap else
                 prior_start.get("attempt") == previous.get("gate_fix_count", 0) + 1)
            and last_at <= access.timestamp(prior_start["at"]) <= access.timestamp(start["at"])
            and prior_plan == plan, "Unstarted gate author differs from the original budget and state")
        source = prior_start.get("repair_source")
        access.require(isinstance(source, dict) and source.get("manifest") == retired.get("source")
            and access.timestamp(prior_start["at"]) <= access.timestamp(source.get("observed_at")) <= access.timestamp(start["at"]),
            "Unstarted gate author source boundary is invalid")
        access.state.match_source(source["manifest"], expected_source, access.repo_read_excludes(value, repo))
        access.require(retry_binding_matches(source.get("review_repair_retry"), previous_reference, legacy_predecessor),
                       "Unstarted gate author source lacks its predecessor")
        normalized = {key: str(access.guarded_resolve(Path(previous[key]).absolute(), value)) for key in
                      ("scope_path", "source_scope_path", "baseline_dir")}
        expected_artifact = {"contract": str(contract_path), "repo": repo, "repo_path": value["repo_paths"][repo],
            "baseline_dir": normalized["baseline_dir"], "touched": normalized["scope_path"], "write_scope": ["**"],
            "evidence_dir": str(root / repo / "author" / prior / "evidence"), "scope_file": normalized["scope_path"],
            "source_scope": normalized["source_scope_path"]}
        artifact, _ = agent.operation_journal.read(artifact_path)
        access.require(artifact == expected_artifact, "Unstarted gate author artifact task differs")
        prior_task = agent.load_task(operations, prior, check_live_role=False)
        prefix = (response.bound_gap_prompt(value, repo, previous_path, previous, artifact_path, prior_capsule,
                                           plan["assessment_path"], plan["criterion_ids"]) if is_gap else
                  response.bound_gate_prompt(value, repo, previous_path, previous, artifact_path, prior_capsule, failures))
        access.require(prior_task.get("session_id") == (None if prior_capsule else current)
            and prior_task.get("host") == task.get("host") and prior_task.get("role_sha256") == task.get("role_sha256")
            and prior_task.get("prompt", "").startswith(prefix), "Unstarted gate author role or task differs")
        if previous_reference is not None:
            access.require(prior_task["prompt"].splitlines().count(marker_util.reference_marker(previous_reference)) == 1,
                           "Unstarted gate author lacks its prior retry reference")
        sealed.extend(load("git_writer_proof").validate_unstarted(contract_path, value, repo, prior, previous, prior_start, access=access))
        previous_reference = {"path": str(marker), "sha256": access.guarded_sha(marker, value)}
        legacy_predecessor = "scope" not in retired and "source_scope" not in retired
        last_at = access.timestamp(source["observed_at"])
        sealed.extend(paths)
    access.require(task["prompt"].splitlines().count(marker_util.reference_marker(previous_reference)) == 1
                   and retry_binding_matches(start.get("repair_source", {}).get("review_repair_retry"),
                                             previous_reference, legacy_predecessor)
                   and last_at <= access.timestamp(start["at"]), "Gate author retry does not bind its predecessor")
    return sealed, expected_source


def validate(contract_path, value, repo, previous_path, previous, request, final, *, access, historical=False):
    is_gap = request.get("action") == "plan-gap"
    identifier = request.get("repair_phase_id")
    access.require(isinstance(identifier, str) and re.fullmatch(r"[A-Za-z0-9_-]+", identifier),
                   "Invalid bound gate repair phase ID")
    root = Path(contract_path).parent
    task_path = root / "tasks" / (identifier + ".json")
    author_dir = root / repo / "author" / identifier
    evidence = author_dir / "evidence"
    capsule = evidence / "capsules" / (identifier + ".json")
    intent = capsule.with_name(identifier + ".intent.json")
    manifest_path = capsule.with_name(identifier + ".manifest.json")
    checkpoint_path = author_dir / "checkpoint.json"
    plan_path = author_dir / ("plan-gap-plan.json" if is_gap else "gate-repair-plan.json")
    start_path, end_path = (root / "telemetry" / (identifier + suffix) for suffix in ("-start.json", "-end.json"))

    def local_read(path):
        access.guard_path(path, value)
        return agent.operation_journal.read(Path(path))[0]

    def local_sha(path):
        access.guard_path(path, value)
        return agent.operation_journal.file_sha256(Path(path))

    field = "plan_gap" if is_gap else "gate_repair"
    access.require(request.get(field + "_task_path") == str(task_path)
                   and request.get(field + "_capsule_path") == request.get("current_capsule_path") == str(capsule)
                   and request.get(field + "_plan_path") == str(plan_path),
                   "Gate repair task, capsule or plan path mismatch")
    start, end, plan = local_read(start_path), local_read(end_path), local_read(plan_path)
    current = previous.get("current_author_agent_id") or previous.get("original_agent_id")
    handoff = request.get("capsule_handoff")
    author = handoff.get("new_agent_id") if isinstance(handoff, dict) else current
    prior_capsule = handoff.get("capsule_path") if isinstance(handoff, dict) else None
    identity = {"run_id": value["run_id"], "workflow": value["workflow"], "repo": repo, "phase_id": identifier,
                "phase": "review-fix" if is_gap else "gate-fix", "action": "plan-gap" if is_gap else "gate-fix"}
    pre_review = previous.get("status") in {"implemented", "edited-unverified"}
    access.require(previous.get("status") in ({"gates-passed"} if is_gap else {"implemented", "edited-unverified", "reviewed", "reviewed-with-findings"})
                   and isinstance(start, dict) and isinstance(end, dict)
                   and all(start.get(key) == item and end.get(key) == item for key, item in identity.items())
                   and start.get("event") == "phase-start" and end.get("event") == "phase-end"
                   and end.get("status") == "passed" and end.get("start_sha256") == local_sha(start_path)
                   and start.get("agent_id") == current and end.get("agent_id") == author
                   and isinstance(author, str) and bool(author.strip()) and start.get("slice_id") is None
                   and end.get("slice_id") is None and start.get("capsule_path") == end.get("capsule_path") == prior_capsule
                   and start.get("previous_state_path") == end.get("previous_state_path") == str(previous_path)
                   and start.get("previous_state_sha256") == end.get("previous_state_sha256") == access.guarded_sha(previous_path, value)
                   and (start.get("round") == end.get("round") == previous.get("latest_review_round", 0) if is_gap else
                        start.get("attempt") == end.get("attempt") == previous.get("gate_fix_count", 0) + 1)
                   and end.get("checkpoint_path") == str(checkpoint_path)
                   and end.get("checkpoint_sha256") == local_sha(checkpoint_path),
                   "Gate repair phase or author binding mismatch")
    access.require(access.timestamp(previous["at"]) <= access.timestamp(start["at"]) <= access.timestamp(end["at"])
                   and (not request.get("at") or access.timestamp(end["at"]) <= access.timestamp(request["at"])),
                   "Gate repair phase is outside the previous-state boundary")
    observed = start.get("repair_source")
    access.require(isinstance(observed, dict) and observed.get("contract_sha256") == access.guarded_sha(contract_path, value)
                   and isinstance(observed.get("manifest"), dict), "Gate repair source observation is missing")
    observed_manifest = observed["manifest"]
    access.require(isinstance(observed_manifest.get("files"), dict)
                   and all(key in observed_manifest for key in ("repo_path", "head", "files"))
                   and observed_manifest.get("fingerprint") == access.state.digest(
                       {key: observed_manifest[key] for key in ("repo_path", "head", "files")})
                   and access.timestamp(start["at"]) <= access.timestamp(observed.get("observed_at")) <= access.timestamp(end["at"]),
                   "Gate repair source observation is invalid")
    state_hash = access.guarded_sha(previous_path, value)
    failure_paths, runner_paths, gate_boundary_paths = [], [], []
    if is_gap:
        gap_path = Path(plan.get("assessment_path", "")) if isinstance(plan, dict) else Path("")
        access.require(gap_path.is_absolute() and request.get("gap_assessment_path") == str(gap_path),
                       "Plan-gap assessment path mismatch")
        gap = local_read(gap_path)
        checker_id = gap.get("agent_checker_phase_id") if isinstance(gap, dict) else None
        access.require(isinstance(checker_id, str) and re.fullmatch(r"[A-Za-z0-9_-]+", checker_id),
                       "Plan-gap assessment lacks its checker phase")
        checker_end = local_read(root / "telemetry" / (checker_id + "-end.json"))
        access.require(isinstance(checker_end, dict)
                       and access.timestamp(checker_end.get("at")) <= access.timestamp(start["at"]),
                       "Plan-gap repair began before the checker finished")
        required = {item["id"] for item in value["criteria"] if repo in item["repos"] and item["mandatory"]
                    and item.get("assessment_repo", repo) == repo}
        allowed = {item["id"] for item in value["criteria"] if repo in item["repos"]}
        criterion_ids = assessment_result.gaps(gap, required, allowed)
        budget = plan.get("budget") if isinstance(plan, dict) else None
        access.require(criterion_ids and plan.get("schema_version") == 1 and plan.get("state_path") == str(previous_path)
                       and plan.get("state_sha256") == state_hash and plan.get("assessment_sha256") == local_sha(gap_path)
                       and plan.get("criterion_ids") == criterion_ids and plan.get("current_author") == current
                       and plan.get("prior_capsule") == prior_capsule and isinstance(budget, dict)
                       and budget.get("state_sha256") == state_hash and budget.get("source_matches_state") is True
                       and budget.get("exhausted") is False and type(budget.get("remaining_passes")) is int
                       and budget["remaining_passes"] > 0, "Plan-gap precheck does not bind the checker and budget")
        failure_paths = [str(gap_path), *access.gap_assessment_proof(contract_path, value, repo, str(gap_path), gap,
                                                                      previous_path, previous,
                                                                      access.event_manifest(value, repo, previous),
                                                                      live=not historical)]
        failures = None
    else:
        failures, failure_paths, runner_paths, gate_boundary_paths = gate_failure_inputs(
            contract_path, value, repo, previous_path, previous, request, start, plan, current, prior_capsule,
            state_hash, pre_review, root, local_read, local_sha, access)
    operation_paths = access.agent_operation_seals(str(contract_path), value, end)
    access.require(bool(operation_paths), "Gate repair lacks operation evidence")
    operations = root / "operations"
    raw = local_read(operations / (identifier + "-task.json"))
    access.require(isinstance(raw, dict) and isinstance(raw.get("locks"), list), "Invalid gate repair task")
    guarded = [operations, Path("/tmp"), value["repo_paths"][repo], raw.get("cwd"), raw.get("role_snapshot_path"),
               raw.get("phase_start_path"), *(operations / (identifier + suffix) for suffix in
               (".lock", "-dispatch.json", "-task.json", "-role.json", "-intent.json", "-result.json",
                "-process.json", "-process-end.json", "-stdout", "-stderr"))]
    for lock in raw["locks"]:
        access.require(isinstance(lock, dict) and isinstance(lock.get("path"), str), "Invalid gate repair lock")
        guarded.append(lock["path"])
    prior_role_paths = []
    original = None
    if not prior_capsule:
        original_id = previous.get("implementation_phase_id")
        access.require(isinstance(original_id, str) and re.fullmatch(r"[A-Za-z0-9_-]+", original_id)
                       and original_id != identifier and previous.get("original_agent_id") == current,
                       "Resumed gate repair lacks the original bound author session")
        original_path = operations / (original_id + "-task.json")
        original = local_read(original_path)
        access.require(isinstance(original, dict) and isinstance(original.get("locks"), list), "Invalid original author task")
        guarded.extend([original_path, original.get("cwd"), original.get("role_snapshot_path"), original.get("phase_start_path")])
        for lock in original["locks"]:
            access.require(isinstance(lock, dict) and isinstance(lock.get("path"), str), "Invalid original author lock")
            guarded.append(lock["path"])
        prior_role_paths.append(str(original_path))
    for path in guarded:
        access.require(isinstance(path, (str, Path)) and Path(path).is_absolute(), "Invalid recorded gate repair path")
        access.guard_path(path, value)
    task = agent.load_task(operations, identifier, check_live_role=False)
    declaration, _ = agent.operation_journal.read(operations / (identifier + "-dispatch.json"))
    agent.validate_dispatch(task, declaration, start)
    access.require(task.get("session_id") == (None if prior_capsule else current),
                   "Gate repair dispatch does not match the authorized author rotation")
    if original is not None:
        access.require(original.get("role") == "implementer" and original.get("host") == task.get("host")
                       and original.get("role_sha256") == task.get("role_sha256"),
                       "Resumed gate repair role differs from the original author session")
    expected_prompt = (response.bound_gap_prompt(value, repo, previous_path, previous, task_path, prior_capsule,
                                                  plan["assessment_path"], plan["criterion_ids"]) if is_gap else
                       response.bound_gate_prompt(value, repo, previous_path, previous, task_path, prior_capsule, failures))
    access.require(task["prompt"].startswith(expected_prompt),
                   "Gate repair task does not bind the failed checks")
    retired_paths, expected_source = retired_author_lineage(contract_path, value, repo, previous_path, previous, identifier, start,
                                            task, plan, prior_capsule, failures, is_gap, access=access)
    access.state.match_source(observed_manifest, expected_source, access.repo_read_excludes(value, repo))
    observation = agent.inspect(operations, identifier, recorded_end=end)
    access.require(observation.get("status") in {"result", "recovered-result"}, "Gate repair response is unavailable")
    actual = observation["agent"]
    access.require(actual.get("status") == "completed" and actual.get("session_id") == author,
                   "Gate repair response identity mismatch")
    result = response.decode_gate(actual["result"])
    access.require(result.get("status") == "done", "Gate repair handoff is not completed")
    draft = Path(result["capsule"])
    access.require(draft.is_relative_to(evidence) and ".." not in draft.parts,
                   "Gate repair draft must remain in its evidence directory")
    matrix = Path(result["matrix"]) if result.get("matrix") is not None else None
    matrix_field = "plan_gap_matrix_path" if is_gap else "gate_repair_matrix_path"
    access.require((matrix is None and request.get(matrix_field) is None)
                   or (matrix is not None and matrix.parent == evidence / "matrix" and matrix.suffix == ".json"
                       and request.get(matrix_field) == request.get("matrix_path") == str(matrix)),
                   "Gate repair matrix differs from the author handoff")
    checkpoint = local_read(checkpoint_path)
    access.require(checkpoint == response.gate_checkpoint(identifier, author, draft, task_path, matrix, hash_file=local_sha),
                   "Gate repair checkpoint differs from the author handoff")
    artifact_task = local_read(task_path)
    normalized = {key: str(access.guarded_resolve(Path(previous[key]).absolute(), value)) for key in
                  ("scope_path", "source_scope_path", "baseline_dir")}
    expected_task = {"contract": str(contract_path), "repo": repo, "repo_path": value["repo_paths"][repo],
                     "baseline_dir": normalized["baseline_dir"], "touched": normalized["scope_path"], "write_scope": ["**"],
                     "evidence_dir": str(evidence), "scope_file": normalized["scope_path"],
                     "source_scope": normalized["source_scope_path"]}
    access.require(artifact_task == expected_task, "Gate repair artifact task does not match the reviewed state")
    draft_value, capsule_value, intent_value = local_read(draft), local_read(capsule), local_read(intent)
    capsule_rules.validate(draft_value, require=access.require)
    manifest = access.state.checked_manifest(manifest_path, loader=local_read)
    expected_intent = {"schema_version": 1, "run_id": value["run_id"], "repo": repo, "target": str(capsule),
                       "written_by": author, "source_fingerprint": manifest["fingerprint"], "draft": draft_value}
    expected_capsule = {**draft_value, "schema_version": 2, "run_id": value["run_id"], "repo": repo,
                        "written_by": author, "source_fingerprint": manifest["fingerprint"],
                        "manifest_path": str(manifest_path)}
    access.require(intent_value == expected_intent and capsule_value == expected_capsule,
                   "Gate repair capsule does not match the observed author and draft")
    access.state.match_source(manifest, final, access.repo_read_excludes(value, repo))
    writer_seals = (load("git_writer_proof").validate(contract_path, value, repo, identifier, previous, start, end, final, access=access)
                    if start.get("writer_git_source") is not None or end.get("writer_git_source") is not None
                    or end.get("writer_git_result") is not None else [])
    return [str(start_path), str(end_path), *gate_boundary_paths, str(task_path), str(plan_path),
            str(checkpoint_path), str(draft), str(capsule), str(intent), str(manifest_path), *failure_paths,
            *([str(matrix)] if matrix else []), *prior_role_paths, *operation_paths, *runner_paths, *writer_seals, *retired_paths]
