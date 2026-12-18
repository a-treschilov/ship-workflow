"""Audit an independent failed-check attribution after slice source changes."""

import hashlib
import json
from pathlib import Path
import re
from types import ModuleType


class GuardedRuntime:
    """Apply the caller's effective policy to nested runtime reads."""

    def __init__(self, base, workflow, contract, value):
        self.base, self.workflow, self.contract, self.value = base, workflow, contract, value

    def __getattr__(self, name):
        return getattr(self.base, name)

    def guard(self, contract, paths):
        if Path(contract) != self.contract:
            raise ValueError("Failed-check proof uses another contract")
        for path in (self.contract, *paths):
            self.workflow.guard_path(path, self.value)


class GuardedJournal:
    """Keep inherited exclusions when a nested validator reads operation evidence."""

    def __init__(self, base, workflow, runtime, value):
        self.base, self.workflow, self.runtime, self.value = base, workflow, runtime, value

    def __getattr__(self, name):
        return getattr(self.base, name)

    def read(self, path):
        self.runtime.guard(self.runtime.contract, [path])
        with self.base.open_regular(path) as handle:
            content = handle.read()
        return json.loads(content), hashlib.sha256(content).hexdigest()

    def file_sha256(self, path):
        self.runtime.guard(self.runtime.contract, [path])
        with self.base.open_regular(path) as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest()

    def open_regular(self, path):
        self.runtime.guard(self.runtime.contract, [path])
        return self.base.open_regular(path)

    def inspect(self, directory, identifier):
        self.base.validate_identifier(identifier)
        self.runtime.guard(self.runtime.contract, [Path(directory), *(Path(directory) / (identifier + suffix) for suffix in
            (".lock", "-intent.json", "-result.json", "-process.json", "-process-end.json", "-stdout", "-stderr"))])
        return self.base.inspect(directory, identifier)


def guarded_module(name, *, journal, injected=None):
    """Execute exactly the helper bytes opened under the effective policy."""
    source = Path(__file__).with_name(name + ".py")
    journal.workflow.guard_path(source, journal.value)
    source = journal.workflow.guarded_resolve(source.parent, journal.value) / source.name
    with journal.open_regular(source) as handle:
        content = handle.read()
    module = ModuleType("ship_failed_check_guarded_" + name)
    module.__file__ = str(source)
    if injected:
        module.__dict__.update(injected)
    exec(compile(content, str(source), "exec"), module.__dict__)
    return module


def recovery_ledger(value, *, workflow, journal):
    # Recovery history may include host or scenario adapters whose transitive
    # imports are not yet bound to the inherited policy.
    if workflow.read_policy(value):
        raise ValueError("Failed-check recovery history cannot yet audit inherited read exclusions")
    probe = guarded_module("recovery_probe", journal=journal)
    return guarded_module("recovery_ledger", journal=journal, injected={"_injected_probe": probe})


def verify(contract_path, repo, path, expected_sha, *, attribution, inherited_policy=()):
    """Reconstruct the checker response, failed operation and original slice owners."""
    workflow, phase = attribution.workflow, attribution.phase
    contract, path = Path(contract_path), Path(path)
    # Refuse before contract validation: some of its nested historical reads
    # do not yet bind their file opens to an inherited exclusion policy.
    if inherited_policy:
        raise ValueError("Failed-check proof cannot yet audit read_excludes safely")
    value = workflow.contract(str(contract), inherited_policy=inherited_policy)
    # Nested lock derivation and agent task validation still have filesystem
    # reads that cannot be bound to this policy across concurrent replacement.
    if workflow.read_policy(value):
        raise ValueError("Failed-check proof cannot yet audit read_excludes safely")
    runtime = GuardedRuntime(attribution.runtime, workflow, contract, value)
    journal = GuardedJournal(attribution.journal, workflow, runtime, value)
    if not path.is_absolute() or workflow.guarded_sha(path, value) != expected_sha:
        raise ValueError("Failed-check attribution changed")
    record = workflow.guarded_load(path, value)
    fields = {"schema_version", "run_id", "repo", "stage", "state_path", "state_sha256", "failed_phase",
              "attribution_phase", "checker_agent_id", "failure_paths", "failed_retry", "slice_states", "routing", "artifact_hashes"}
    if (not isinstance(record, dict) or set(record) != fields or record.get("schema_version") != 1
            or record.get("run_id") != value["run_id"] or record.get("repo") != repo
            or record.get("stage") not in {"pre-review", "gates"} or repo not in value.get("slice_schedules", {})):
        raise ValueError("Invalid failed-check attribution")
    seals = record["artifact_hashes"]
    if not isinstance(seals, dict):
        raise ValueError("Failed-check attribution lacks its artifact seals")
    workflow.check_seals(seals, value)
    state_path = Path(record["state_path"])
    events = workflow.history(contract.parent / repo, value)
    matches = [(candidate, event) for _, candidate, event in events if candidate == state_path]
    if (len(matches) != 1 or workflow.guarded_sha(state_path, value) != record["state_sha256"]
            or seals.get(str(state_path)) != record["state_sha256"]):
        raise ValueError("Failed-check attribution predecessor changed")
    previous = matches[0][1]
    statuses = {"pre-review": {"implemented", "edited-unverified"}, "gates": {"reviewed", "reviewed-with-findings"}}
    if previous.get("status") not in statuses[record["stage"]]:
        raise ValueError("Failed-check attribution has the wrong predecessor")
    state_hash, kind, failed_id = record["state_sha256"], record["stage"], record["failed_phase"]
    if (not isinstance(failed_id, str) or not re.fullmatch(r"auto-" + re.escape(kind) + "-" + re.escape(state_hash)
                                                          + r"(?:-retry-[1-9][0-9]*)?", failed_id)):
        raise ValueError("Invalid attributed check phase")
    gate_path = previous.get("slice_gate_path")
    if (not isinstance(gate_path, str) or previous.get("artifact_hashes", {}).get(gate_path) != seals.get(gate_path)):
        raise ValueError("Attribution does not seal the integrated slice gate")
    gate = workflow.guarded_load(gate_path, value)
    schedule_path = value["slice_schedules"][repo]["path"]
    schedule, plan = workflow.checked_slice_schedule(value, repo, schedule_path)
    items = {item["id"]: item for item in schedule["slices"]}
    slices = record["slice_states"]
    if (not isinstance(gate, dict) or not isinstance(gate.get("slices"), dict) or not isinstance(slices, dict)
            or set(gate["slices"]) != set(items) or set(slices) != set(items)):
        raise ValueError("Attribution slice schedule changed")
    names, owners = workflow.source_names(value, repo), {}
    for identifier, item in items.items():
        reference = slices[identifier]
        if not isinstance(reference, dict) or set(reference) != {"path", "sha256", "author_agent_id"}:
            raise ValueError("Invalid attributed slice reference")
        rows = workflow.history(contract.parent / repo / "slices" / identifier, value)
        original = [(candidate, event) for _, candidate, event in rows if str(candidate) == reference["path"]]
        if (len(original) != 1 or original[0][1].get("status") != "accepted"
                or reference["sha256"] != gate["slices"][identifier]
                or seals.get(reference["path"]) != reference["sha256"]
                or workflow.guarded_sha(reference["path"], value) != reference["sha256"]
                or original[0][1].get("author_agent_id") != reference["author_agent_id"]):
            raise ValueError("Attributed original slice or author changed")
        touched = original[0][1].get("touched")
        if not isinstance(touched, list) or not all(workflow.in_scope(p, item["write_scope"], names) for p in touched):
            raise ValueError("Attributed original writer exceeds the slice scope")
        for key in names.keys(touched):
            owners.setdefault(key, []).append(identifier)
    operations = contract.parent / "operations"
    start_path, end_path = (contract.parent / "telemetry" / (failed_id + suffix) for suffix in ("-start.json", "-end.json"))
    task_path = operations / (failed_id + "-gate-task.json")
    for candidate in (start_path, end_path, task_path):
        workflow.guard_path(candidate, value)
    runtime.guard(contract, [start_path, end_path, task_path])
    start, start_sha = journal.read(start_path)
    end, _ = journal.read(end_path)
    gate_task, _ = journal.read(task_path)
    identity = {"run_id": value["run_id"], "workflow": value["workflow"], "repo": repo, "phase_id": failed_id, "phase": kind}
    if (not isinstance(start, dict) or not isinstance(end, dict) or not isinstance(gate_task, dict)
            or any(start.get(key) != expected or end.get(key) != expected for key, expected in identity.items())
            or start.get("event") != "phase-start" or end.get("event") != "phase-end"
            or end.get("status") != "failed" or end.get("start_sha256") != start_sha
            or gate_task.get("id") != failed_id or gate_task.get("state_path") != str(state_path)
            or gate_task.get("state_sha256") != state_hash or gate_task.get("contract_path") != str(contract)
            or gate_task.get("contract_sha256") != workflow.guarded_sha(contract, value)):
        raise ValueError("Attribution does not bind a failed check operation")
    argv = gate_task.get("argv")
    project = gate_task.get("cwd")
    if not isinstance(argv, list) or not isinstance(project, str) or not Path(project).is_absolute():
        raise ValueError("Attributed check task is invalid")
    flag = "--deliverable-manifest"
    if argv.count(flag) > 1 or (flag in argv and (kind != "pre-review" or argv.index(flag) + 1 >= len(argv))):
        raise ValueError("Attributed check deliverable binding is invalid")
    delivery = argv[argv.index(flag) + 1] if flag in argv else None
    if kind == "pre-review" and bool(delivery) != bool(value.get("deliverables", {}).get(repo)):
        raise ValueError("Attributed check deliverable is missing or unexpected")
    if delivery is not None:
        pointer = contract.parent / "deliverables" / repo / ("auto-" + state_hash) / "selection.json"
        workflow.guard_path(pointer, value)
        selection = workflow.guarded_load(pointer, value)
        if (not isinstance(selection, dict) or selection.get("state_sha256") != state_hash
                or selection.get("manifest_path") != delivery
                or selection.get("manifest_sha256") != workflow.guarded_sha(delivery, value)):
            raise ValueError("Attributed check deliverable selection changed")
    retry = re.search(r"-retry-([1-9][0-9]*)$", failed_id)
    attempt = int(retry.group(1)) if retry else 0
    expected_id, _, _, _, expected_argv = attribution.gates.parameters(contract, value, repo, previous, state_hash,
                                                                         kind, attempt, delivery)
    expected_locks = workflow.repo_handoffs.consumer_locks(value, repo, workflow=workflow, journal=journal)
    if (expected_id != failed_id or argv != expected_argv or gate_task.get("locks") != expected_locks
            or gate_task != {"schema_version": 1, "id": failed_id, "contract_path": str(contract),
                             "contract_sha256": workflow.guarded_sha(contract, value), "state_path": str(state_path),
                             "state_sha256": state_hash, "cwd": project, "argv": expected_argv, "locks": expected_locks}):
        raise ValueError("Attributed check task differs from its declared operation")
    for suffix in (".lock", "-intent.json", "-result.json", "-process.json", "-process-end.json", "-stdout", "-stderr"):
        workflow.guard_path(operations / (failed_id + suffix), value)
    observed = journal.inspect(operations, failed_id)
    if observed.get("status") == "finished":
        if observed.get("result", {}).get("exit_code") != 1:
            raise ValueError("Attributed check did not fail")
        suffixes = ("-gate-task.json", "-intent.json", "-result.json", "-stdout", "-stderr")
    elif observed.get("status") == "uncertain" and observed.get("process", {}).get("status") == "exited":
        process = observed["process"]
        if process.get("deadline_expired") or any(journal.file_sha256(operations / (failed_id + suffix)) != process.get(key)
                for suffix, key in (("-stdout", "stdout_sha256"), ("-stderr", "stderr_sha256"))):
            raise ValueError("Attributed check process output changed")
        suffixes = ("-gate-task.json", "-intent.json", "-process.json", "-process-end.json", "-stdout", "-stderr")
    else:
        raise ValueError("Attributed check operation is not confirmed complete")
    journal.require_same_request(observed.get("intent"), gate_task.get("argv"), gate_task.get("cwd"), None,
                                 gate_task.get("locks"), str(contract))
    phase_paths = [operations / (failed_id + suffix) for suffix in suffixes] + [start_path, end_path]
    if delivery is not None:
        phase_paths.append(pointer)
    if kind == "pre-review":
        with journal.open_regular(operations / (failed_id + "-stdout")) as handle:
            summary = json.load(handle)
        repos = summary.get("repos") if isinstance(summary, dict) else None
        entry = repos.get(repo) if isinstance(repos, dict) and set(repos) == {repo} else None
        checks = entry.get("checks") if isinstance(entry, dict) else None
        if (not isinstance(summary, dict) or summary.get("command") != "checks" or summary.get("status") != "failed"
                or summary.get("exit_code") != 1 or not isinstance(entry, dict)
                or entry.get("group") != "pre_review_checks"):
            raise ValueError("Attributed pre-review summary changed")
    else:
        checks = end.get("gate_results")
    group = "pre_review_checks" if kind == "pre-review" else "required_gates"
    declared = {item["id"] for item in value[group][repo]}
    if not isinstance(checks, dict) or set(checks) != declared:
        raise ValueError("Attributed check results are missing")
    failures = sorted(key for key, item in checks.items() if isinstance(item, dict) and item.get("status") == "failed")
    failure_paths = record["failure_paths"]
    if not failures or not set(failures) <= declared or not isinstance(failure_paths, dict) or set(failure_paths) != set(failures):
        raise ValueError("Attributed failures do not match the recorded phase")
    failure_logs, failure_seals = {}, []
    for check_id in failures:
        output = contract.parent / kind / repo / failed_id
        failure_path = workflow.check_paths.artifact(output, check_id, "-record.json")
        log = workflow.check_paths.artifact(output, check_id, ".log")
        if failure_paths[check_id] != str(failure_path):
            raise ValueError("Attributed failure path changed")
        proof = workflow.gate_failure_proof(value, repo, str(failure_path), previous, historical_seals=seals)
        failure = workflow.guarded_load(failure_path, value)
        execution = workflow.guarded_load(failure["execution_record"], value)
        item = checks[check_id]
        if (not isinstance(execution, dict) or execution.get("log") != str(log) or item.get("selected") is not True
                or type(item.get("exit_code")) is not int or item["exit_code"] == 0
                or failure.get("exit_code") != item["exit_code"] or str(log) not in failure.get("artifact_hashes", {})
                or (kind == "pre-review" and item.get("evidence") != {"path": str(failure_path), "sha256": seals.get(str(failure_path))})):
            raise ValueError("Attributed failure differs from its log and evidence")
        failure_logs[check_id] = str(log)
        failure_seals.extend(proof)
    failure_seals.extend(str(candidate) for candidate in phase_paths)
    binding = record["failed_retry"]
    if retry:
        prior = ["auto-" + kind + "-" + state_hash + ("-retry-" + str(number) if number else "")
                 for number in range(attempt)]
        if (not isinstance(binding, dict) or not {"successful_phase", "retired_phases"} <= set(binding)
                or set(binding) - {"successful_phase", "retired_phases", "recovery_requests"}
                or binding.get("successful_phase") != failed_id or binding.get("retired_phases") != prior
                or not isinstance(binding.get("recovery_requests", {}), dict)):
            raise ValueError("Invalid attributed check retry binding")
        recovered = binding.get("recovery_requests", {})
        technical = (value.get("autonomy") or {}).get("technical_retries", 0)
        recovery_limit = (value.get("autonomy") or {}).get("recovery_retries", 0)
        if (not set(recovered) <= set(prior) or len(prior) - len(recovered) > technical
                or len(recovered) > recovery_limit or ("recovery_requests" in binding and not recovered)):
            raise ValueError("Attributed check retry exceeds its budgets")
        retirement = attribution.gates.preintent_retry if kind == "pre-review" else attribution.gates.gate_preintent_retry
        if recovered:
            ledger = recovery_ledger(value, workflow=workflow, journal=journal)
        else:
            ledger = None
        for identifier in prior:
            if identifier in recovered:
                item = ledger.successful(contract, value, repo, state_hash, identifier,
                                         workflow=workflow, journal=journal, runtime=runtime, live=False)
                if item is None or item["request_path"] != recovered[identifier]:
                    raise ValueError("Attributed check recovery binding changed")
                failure_seals.extend(item["paths"])
            else:
                failure_seals.extend(retirement.validate(contract, value, repo, identifier, state_hash,
                                                          workflow=workflow, journal=journal, live=False))
    elif binding is not None:
        raise ValueError("Unexpected attributed check retry binding")
    frozen_paths = [str(contract), str(state_path), previous["source_manifest"], gate_path, schedule_path,
                    *failure_seals, *(reference["path"] for reference in slices.values())]
    if not set(frozen_paths) <= seals.keys():
        raise ValueError("Attribution does not seal its failure and source inputs")
    frozen = {name: seals[name] for name in frozen_paths}
    manifest = workflow.manifest(value, repo, previous["source_manifest"])
    sites = {name for name, digest in manifest["files"].items() if digest != workflow.state.MISSING}
    context = {"state_path": str(state_path), "state_sha256": state_hash, "phase_id": failed_id,
               "source_manifest": previous["source_manifest"], "failure_logs": failure_logs, "failure_paths": failure_paths,
               "sites": sites, "frozen_hashes": frozen, "failed_retry": binding}
    identifier = "auto-slice-check-attribution-" + state_hash + "-" + workflow.state.digest(
        {"phase": failed_id, "failures": failure_paths})
    if record["attribution_phase"] != identifier or path != contract.parent / repo / "failed-check-attribution" / (identifier + ".json"):
        raise ValueError("Invalid failed-check attribution location")
    checker_start = contract.parent / "telemetry" / (identifier + "-start.json")
    checker_end = contract.parent / "telemetry" / (identifier + "-end.json")
    dispatch_path = operations / (identifier + "-dispatch.json")
    for candidate in (checker_start, checker_end, dispatch_path):
        if str(candidate) not in seals:
            raise ValueError("Attribution checker boundary is not sealed")
        workflow.guard_path(candidate, value)
    begin, begin_sha = journal.read(checker_start)
    end, _ = journal.read(checker_end)
    for suffix in (".lock", "-task.json", "-role.json", "-dispatch.json", "-intent.json", "-result.json",
                   "-process.json", "-process-end.json", "-stdout", "-stderr"):
        workflow.guard_path(operations / (identifier + suffix), value)
    frozen_task = workflow.guarded_load(operations / (identifier + "-task.json"), value)
    if not isinstance(frozen_task, dict) or not isinstance(frozen_task.get("cwd"), str):
        raise ValueError("Attribution checker task is invalid")
    workflow.guard_path(Path(frozen_task["cwd"]), value)
    task = phase.agent_operation.load_task(operations, identifier, check_live_role=False, expected_task=frozen_task)
    dispatch, _ = journal.read(dispatch_path)
    phase.agent_operation.validate_dispatch(task, dispatch, begin)
    anchor = {"previous_state_path": str(state_path), "previous_state_sha256": state_hash, "review_source_policy": "bound"}
    identity = {"run_id": value["run_id"], "workflow": value["workflow"], "repo": repo,
                "phase_id": identifier, "phase": "static-check", "action": kind, "slice_id": None, **anchor}
    prefix = phase.static_check_prefix(value, repo, kind, None, state_path, previous)
    if (not isinstance(begin, dict) or not isinstance(end, dict) or task.get("role") != "plan-checker"
            or task.get("session_id") is not None or task.get("prompt") != prefix + attribution.prompt(contract, value, repo, kind, context)
            or any(begin.get(key) != expected or end.get(key) != expected for key, expected in identity.items())
            or begin.get("event") != "phase-start" or end.get("event") != "phase-end"
            or end.get("status") != "passed" or end.get("start_sha256") != begin_sha):
        raise ValueError("Attribution checker does not bind the recorded failed check")
    operation_paths = workflow.agent_operation_seals(str(contract), value, end)
    if not operation_paths or not set(operation_paths) <= seals.keys():
        raise ValueError("Attribution checker operation is not sealed")
    for boundary in (begin, end):
        source = boundary.get("review_source")
        if (not isinstance(source, dict) or source.get("state_sha256") != state_hash
                or source.get("contract_sha256") != workflow.guarded_sha(contract, value)
                or not isinstance(source.get("manifest"), dict)):
            raise ValueError("Attribution checker source boundary changed")
        workflow.state.match_source(source["manifest"], manifest, workflow.repo_read_excludes(value, repo))
    if not (workflow.timestamp(previous["at"]) <= workflow.timestamp(begin["at"])
            <= workflow.timestamp(begin["review_source"].get("observed_at")) <= workflow.timestamp(end["at"])
            <= workflow.timestamp(end["review_source"].get("observed_at"))):
        raise ValueError("Attribution checker source times changed")
    failed_end, _ = journal.read(end_path)
    if not (workflow.timestamp(start["at"]) <= workflow.timestamp(failed_end["at"]) <= workflow.timestamp(begin["at"])):
        raise ValueError("Attribution predates the failed check")
    checked = phase.agent_operation.inspect(operations, identifier, recorded_end=end, expected_task=task,
                                            read_policy=lambda _: workflow.read_policy(value),
                                            evidence_loader=lambda: guarded_module("agent_operation_evidence", journal=journal))
    agent = checked.get("agent", {})
    if (checked.get("status") not in {"result", "recovered-result"} or agent.get("status") != "completed"
            or agent.get("session_id") != end.get("agent_id") or agent.get("session_id") != record["checker_agent_id"]):
        raise ValueError("Attribution checker identity is not independently observed")
    workflow.require_independent_checker(value, agent["session_id"])
    response = guarded_module("slice_failed_check_result", journal=journal).decode(agent.get("result"), failure_logs, sites)
    if "checks" not in response:
        raise ValueError("Attribution checker did not return observations")
    routed = guarded_module("slice_failed_check_routing", journal=journal).route(response["checks"], set(failures), items, owners, names,
                            set(names.keys(previous.get("scope", []))), workflow=workflow, groups=plan["groups"])
    if routed != record["routing"] or plan["schedule_sha256"] != seals.get(schedule_path):
        raise ValueError("Attribution routing differs from the independent observation")
    return record
