#!/usr/bin/env python3
"""Run contract-declared checks as the orchestrator and record them as bound evidence.

Usage:
  python3 -I -B ship_run_checks.py --contract C --repo R --scope SCOPE_JSON --out-dir DIR \
      --group {preflight_checks,pre_review_checks,required_gates} [--ids a,b] [--stop-on-fail]
  python3 -I -B ship_run_checks.py gates --contract C --repo R --scope SCOPE_JSON \
      --out-dir DIR --phase-id ID [--ids a,b] [--stop-on-fail]

`gates` runs the required_gates group and wraps it with phase-start/phase-end telemetry.

For each check with a declared `argv`, or empirical check with a legacy `command`, this script:
  1. captures the source manifest before (helper `capture`, same scope the transition will use),
  2. runs the argv directly or the exact legacy command through the shell, saving output and the real exit code,
  3. captures the manifest after,
  4. writes the evidence input (producer=orchestrator, claim = check id, exact command identity),
  5. calls the helper `record-evidence`, preserving failed results as `status: failed` with a `reason`.

It never decides success semantics: the exit code of the declared command is the result. Probes that guard shared
resources (for example a preflight check that exits non-zero when a scratch DB is busy) therefore bind real
immediately-before-run observations to the run. Existing outputs are never overwritten (write-once).
"""
import argparse
import contextlib
import fcntl
import hashlib
import importlib.util
import io
import json
import os
import shlex
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

HELPER = Path(__file__).with_name("ship_state.py")
DEFAULT_SCOPE = "Inputs used by the declared command."


def record_gate_boundary(workflow, contract_path, out, **boundary):
    run = Path(contract_path).resolve().parent
    policies = workflow.state.contract_read_policy(contract_path)
    workflow.state.guard_excluded_paths(run, policies, pinned=bool(policies))
    with workflow.state.open_directory(run) as fd:
        fcntl.flock(fd, fcntl.LOCK_EX)
        result = workflow.phase_from_flags(contract_path, str(out), **boundary)
        workflow.state.capture_usage_locked(run, policies)
        return result


def run(argv, **kwargs):
    return subprocess.run(argv, capture_output=True, text=True, errors="replace", **kwargs)


def capture(state, repo_path, scope, out, excludes, read_excludes, policies):
    try:
        destination = state.guard_excluded_paths(out.absolute(), policies, pinned=bool(policies))
        captured = state.capture(repo_path, scope, excludes, read_excludes, policies=policies)
        state.write_once(destination, captured, pinned=True)
    except (ValueError, OSError, KeyError, TypeError, subprocess.CalledProcessError) as error:
        raise SystemExit(f"capture failed: {error}") from error


def workflow_module():
    spec = importlib.util.spec_from_file_location("run_checks_workflow", HELPER.with_name("ship_workflow.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_contract(contract_path):
    workflow = workflow_module()
    if workflow.state.controller_binding.current() is not None:
        return workflow.contract(contract_path)
    return json.loads(Path(contract_path).read_text())


def revalidate_controller_contract(workflow, contract_path):
    if workflow.state.controller_binding.current() is not None:
        workflow.state.contract_read_policy(contract_path)


def checks_module():
    spec = importlib.util.spec_from_file_location("run_checks_checks", HELPER.with_name("ship_checks.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def scenario_module():
    source = HELPER.parent.parent / "lib" / "scenario_observation.py"
    spec = importlib.util.spec_from_file_location("run_checks_scenario_observation", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write_text_once(state, path, text):
    state.write_text_exclusive(path, text)


def scenario_dependencies(workflow, value, contract, repo, boundary, directory):
    """Capture the current source of every other repository in the same scenario."""
    scenario_ids = set(value["acceptance"]["criterion_ids"])
    participants = {item for criterion in value["criteria"]
                    if criterion["id"] in scenario_ids and repo in criterion["repos"]
                    for item in criterion["repos"]} - {repo}
    root = contract.parent
    policies = workflow.read_policy(value)
    observations = {}
    for dependency in sorted(participants):
        events = workflow.history(root / dependency, value)
        workflow.require(events and (boundary != "before" or events[-1][2].get("status") == "initialized"),
                         "Scenario dependency must be initialized before any scenario edits")
        workflow.validate_history(str(contract), dependency)
        state_path, state = events[-1][1:]
        initial = events[0][2]
        workflow.require(initial.get("status") == "initialized", "Missing initialized scenario dependency")
        dependencies, exclusions = initial.get("source_scope", []), initial.get("excludes", [])
        scope = sorted(set(state.get("scope", [])) | set(state.get("source_scope", [])) | set(dependencies))
        workflow.fresh(value, dependency, state["source_manifest"], scope, exclusions)
        stem = "dependency-" + workflow.state.digest(dependency)
        before, after = directory / (stem + "-before.json"), directory / (stem + "-after.json")
        capture(workflow.state, value["repo_paths"][dependency], scope, before, exclusions,
                workflow.repo_read_excludes(value, dependency), policies)
        workflow.state.match_source(workflow.manifest(value, dependency, str(before)),
                                    workflow.event_manifest(value, dependency, state),
                                    workflow.repo_read_excludes(value, dependency))
        observations[dependency] = {"state_path": str(state_path), "state_sha256": workflow.guarded_sha(state_path, value),
                                    "before_manifest": str(before), "after_manifest": str(after),
                                    "before_sha256": workflow.guarded_sha(before, value),
                                    "scope": scope, "excludes": exclusions}
    return observations


def finish_scenario_dependencies(workflow, value, contract, observations):
    """Reject source or lifecycle drift while retaining both dependency observations."""
    policies = workflow.read_policy(value)
    artifacts = []
    for repo, item in observations.items():
        workflow.require(workflow.guarded_sha(item["before_manifest"], value) == item["before_sha256"],
                         "Scenario dependency observation changed during execution")
        capture(workflow.state, value["repo_paths"][repo], item["scope"], Path(item["after_manifest"]),
                item["excludes"], workflow.repo_read_excludes(value, repo), policies)
        workflow.state.match_source(workflow.manifest(value, repo, item["before_manifest"]),
                                    workflow.manifest(value, repo, item["after_manifest"]),
                                    workflow.repo_read_excludes(value, repo))
        events = workflow.history(contract.parent / repo, value)
        workflow.require(events and str(events[-1][1]) == item["state_path"]
                         and workflow.guarded_sha(events[-1][1], value) == item["state_sha256"],
                         "Scenario dependency state changed during observation")
        workflow.validate_history(str(contract), repo)
        workflow.fresh(value, repo, item["after_manifest"], item["scope"], item["excludes"])
        artifacts.extend([item["before_manifest"], item["after_manifest"], item["state_path"]])
    return artifacts


def observe_scenario(contract_path, repo, out_dir, boundary):
    """Observe a declared scenario on the current source without publishing lifecycle evidence."""
    workflow = workflow_module()
    value = workflow.contract(contract_path)
    workflow.require(value.get("workflow") == "fix" and value.get("acceptance", {}).get("mode") == "scenario-probe",
                     "Scenario observation requires a scenario-probe fix contract")
    workflow.require(repo in value["repos"] and repo in value["acceptance"]["scenario_probes"],
                     "Unknown scenario probe repository")
    workflow.require(boundary in {"before", "after"}, "Scenario observation requires a boundary")
    contract = workflow.guarded_resolve(contract_path, value)
    root = contract.parent
    workflow.require(isinstance(out_dir, str) and Path(out_dir).is_absolute(), "Scenario output must be absolute")
    directory = workflow.guarded_resolve(Path(out_dir), value)
    allowed = workflow.guarded_resolve(root / "scenario-observations" / repo, value)
    workflow.require(allowed != root and allowed.is_relative_to(root) and directory.parent == allowed
                     and directory.name not in {"", ".", ".."},
                     "Scenario output must be a unique directory under this run and repository")
    workflow.state.relative_path(directory.name)
    policies = workflow.read_policy(value)
    workflow.state.guard_excluded_paths(directory, policies, pinned=bool(policies))
    events = workflow.history(root / repo, value)
    expected_status = "initialized" if boundary == "before" else "gates-passed"
    workflow.require(events and events[-1][2].get("status") == expected_status,
                     "Scenario observation requires its current source state")
    previous_path, previous = events[-1][1:]
    previous_hash = workflow.guarded_sha(previous_path, value)
    contract_hash = workflow.guarded_sha(contract, value)
    workflow.validate_history(str(contract), repo)
    initial = events[0][2]
    workflow.require(initial.get("status") == "initialized", "Missing initialized scenario source")
    dependencies, exclusions = initial.get("source_scope", []), initial.get("excludes", [])
    scope = sorted(set(previous.get("scope", [])) | set(previous.get("source_scope", [])) | set(dependencies))
    workflow.fresh(value, repo, previous["source_manifest"], scope, exclusions)
    workflow.require(not workflow.guarded_exists(directory, value), "Scenario output already exists")
    workflow.mark_work_started(str(contract), repo)
    with workflow.state.open_directory(allowed, create=True) as parent:
        os.mkdir(directory.name, dir_fd=parent)
    before, after = directory / "before.json", directory / "after.json"
    capture(workflow.state, value["repo_paths"][repo], scope, before, exclusions,
            workflow.repo_read_excludes(value, repo), policies)
    workflow.state.match_source(workflow.manifest(value, repo, str(before)),
                                workflow.event_manifest(value, repo, previous), workflow.repo_read_excludes(value, repo))
    before_hash = workflow.guarded_sha(before, value)
    dependencies = scenario_dependencies(workflow, value, contract, repo, boundary, directory)
    probe = value["acceptance"]["scenario_probes"][repo]
    check = {**probe, "id": "scenario.probe"}
    inputs_dir = directory / "inputs"
    inputs, input_observation = workflow.before_check_inputs(value, repo, check, inputs_dir,
                                                              pinned_out_dir=inputs_dir)
    input_hashes_before = workflow.seal_files(inputs, value)
    result = scenario_module().execute(probe, boundary, value["repo_paths"][repo], sanitize=checks_module().sanitize)
    revalidate_controller_contract(workflow, str(contract))
    scenario_module().verify_result(probe, boundary, result, stdout=result["stdout"], stderr=result["stderr"])
    stdout, stderr = directory / "stdout.log", directory / "stderr.log"
    write_text_once(workflow.state, stdout, result.pop("stdout"))
    write_text_once(workflow.state, stderr, result.pop("stderr"))
    inputs, input_bindings = workflow.after_check_inputs(value, check, inputs, input_observation)
    capture(workflow.state, value["repo_paths"][repo], scope, after, exclusions,
            workflow.repo_read_excludes(value, repo), policies)
    workflow.state.match_source(workflow.manifest(value, repo, str(before)), workflow.manifest(value, repo, str(after)),
                                workflow.repo_read_excludes(value, repo))
    current = workflow.contract(str(contract))
    current_events = workflow.history(root / repo, current)
    workflow.require(workflow.guarded_sha(contract, current) == contract_hash and current_events
                     and current_events[-1][1] == previous_path
                     and workflow.guarded_sha(previous_path, current) == previous_hash,
                     "Scenario contract or state changed during observation")
    workflow.validate_history(str(contract), repo)
    workflow.require(workflow.guarded_sha(before, current) == before_hash,
                     "Scenario source observation changed during execution")
    workflow.check_seals(input_hashes_before, current)
    workflow.fresh(current, repo, str(after), scope, exclusions)
    dependency_artifacts = finish_scenario_dependencies(workflow, current, contract, dependencies)
    artifacts = [str(before), str(after), str(stdout), str(stderr), *inputs, *dependency_artifacts]
    local_inputs = [path for path in probe.get("input_paths", [])
                    if path not in probe.get("external_input_stores", {})]
    local_binding = workflow.artifact_reference(inputs_dir / "manifest.json", current) if local_inputs else None
    observation = {"schema_version": 2, "run_id": value["run_id"], "repo": repo, "boundary": boundary,
                   "scenario": value["acceptance"]["original_scenario"], "probe_sha256": workflow.state.digest(probe),
                   "contract_sha256": contract_hash, "state_path": str(previous_path), "state_sha256": previous_hash,
                   "before_manifest": str(before), "before_sha256": before_hash, "after_manifest": str(after),
                   "input_snapshot_hashes": input_hashes_before, "stdout_log": str(stdout),
                   "stderr_log": str(stderr), "input_bindings": input_bindings, "local_input_binding": local_binding,
                   "dependencies": dependencies, **result,
                   "artifact_hashes": workflow.seal_files(artifacts, current)}
    output = directory / "observation.json"
    workflow.state.write_once(output, observation, pinned=True)
    return observation, str(output), workflow.guarded_sha(output, current)


def group_checks(contract, repo, group, workflow):
    checks = list(contract[group][repo])
    if group == "preflight_checks":
        checks.extend(item for item in contract.get("prerequisites", [])
                      if item.get("repo") == repo and workflow.contract_rules.is_autonomous_prerequisite(item))
    return checks


def run_group(contract_path, contract, repo, scope, out_dir, group, wanted, stop_on_fail, *,
              deliverable_manifest=None, slice_id=None, schedule=None, progress=None, summary=None, empirical_only=False):
    """Publish a durable direct-check boundary before running any configured command."""
    workflow = workflow_module()
    with workflow._load_internal("direct_check_boundary").track(contract_path, repo, out_dir, group, workflow=workflow,
                                                               slice_id=slice_id) as boundary:
        return _run_group(contract_path, contract, repo, scope, out_dir, group, wanted, stop_on_fail,
                          deliverable_manifest=deliverable_manifest, slice_id=slice_id, schedule=schedule,
                          progress=progress, summary=summary, empirical_only=empirical_only, boundary=boundary)


def _run_group(contract_path, contract, repo, scope, out_dir, group, wanted, stop_on_fail, *,
              deliverable_manifest=None, slice_id=None, schedule=None, progress=None, summary=None, empirical_only=False,
              boundary=None):
    repo_path = contract["repo_paths"][repo]
    workflow = workflow_module()
    if (contract.get("external_stores") or workflow.staged_deliverables(contract, repo) or deliverable_manifest
            or any(workflow.contract_rules.is_autonomous_prerequisite(item)
                   for item in contract.get("prerequisites", []))):
        contract = workflow.contract(contract_path)
    item = workflow.selected_slice(contract, repo, slice_id, schedule)
    read_excludes = workflow.repo_read_excludes(contract, repo)
    policies = workflow.read_policy(contract)
    workflow.state.guard_excluded_paths(Path(out_dir).absolute(), policies)
    source_scope = workflow.scope_input(Path(scope).absolute(), contract)
    checks = [c for c in group_checks(contract, repo, group, workflow)
              if (not empirical_only or c.get("kind") == "empirical")
              and ("argv" in c or (c.get("kind") == "empirical" and "command" in c))
              and (c["id"] in wanted or (not wanted and progress is None))]
    if wanted and {c["id"] for c in checks} != wanted:
        raise SystemExit("Unknown or non-executable check id requested")
    out_dir = workflow.guarded_resolve(Path(out_dir).absolute(), contract)
    output_run = workflow.state.output_run_root(out_dir, policies)
    contract_run = workflow.guarded_resolve(contract_path, contract).parent
    if output_run is not None and output_run != contract_run:
        raise SystemExit("Check output cannot be written inside a different run")
    sanitize = checks_module().sanitize
    dependencies, exclusions = workflow.capture_policy(contract_path, repo)
    effective_scope = out_dir / "capture-scope.json"
    if effective_scope.exists():
        raise SystemExit("capture scope already exists; use a new --out-dir")
    scope_paths = sorted(set(source_scope) | set(dependencies))
    if not checks:
        with workflow.prepare_run_artifact(contract_path, repo):
            if effective_scope.exists():
                raise SystemExit("capture scope already exists; use a new --out-dir")
            write_text_once(workflow.state, effective_scope, json.dumps(scope_paths))
        return {}
    workflow.mark_work_started(contract_path, repo)
    write_text_once(workflow.state, effective_scope, json.dumps(scope_paths))
    results = {}
    for check in checks:
        delivery = workflow.check_delivery(contract, repo, group, deliverable_manifest, slice_item=item)
        cid = check["id"]
        prefix = workflow.check_paths.prefix(out_dir, cid)
        workflow.state.guard_excluded_paths(prefix.parent.absolute(), policies)
        with workflow.state.open_directory(prefix.parent, create=True):
            pass
        marker = Path(str(prefix) + ".exit")
        if marker.exists():
            raise SystemExit(f"{cid}: output already exists in {out_dir}; use a new --out-dir (write-once)")
        before, after = Path(str(prefix) + "-before.json"), Path(str(prefix) + "-after.json")
        log = Path(str(prefix) + ".log")
        capture(workflow.state, repo_path, scope_paths, before, exclusions, read_excludes, policies)
        inputs_dir = Path(str(prefix) + "-inputs")
        inputs, observed = workflow.before_check_inputs(contract, repo, check, inputs_dir,
                                                        pinned_out_dir=inputs_dir)
        command = workflow.check_command(check)
        # A bound worker may continue its own check batch after a command returns.
        # A different writer still needs confirmation that the outer group exited.
        if boundary is not None:
            boundary.unconfirmed = True
        done = (run(check["argv"], cwd=repo_path) if "argv" in check
                else run(command, cwd=repo_path, shell=True))
        revalidate_controller_contract(workflow, contract_path)
        if summary is not None:
            summary[cid].update(status="unverified", exit_code=done.returncode,
                                reason="execution completed; evidence recording did not complete")
        if progress is not None:
            progress[cid].update(status="unverified", exit_code=done.returncode,
                                 reason="execution completed; evidence recording did not complete")
        write_text_once(workflow.state, log, sanitize((done.stdout + "\n--- stderr ---\n" + done.stderr).encode()))
        if summary is not None:
            summary[cid]["log"] = workflow.artifact_reference(log, contract)
        write_text_once(workflow.state, marker, f"{done.returncode}\n")
        inputs, bindings = workflow.after_check_inputs(contract, check, inputs, observed)
        workflow.require(delivery == workflow.check_delivery(contract, repo, group, deliverable_manifest, slice_item=item),
                         "Deliverable version changed during execution")
        capture(workflow.state, repo_path, scope_paths, after, exclusions, read_excludes, policies)
        status = "passed" if done.returncode == 0 else "failed"
        execution = Path(str(prefix) + "-execution.json")
        artifacts = [str(log), str(marker), str(execution), *inputs]
        local_paths = [path for path in check.get("input_paths", []) if path not in check.get("external_input_stores", {})]
        local_reference = None
        if local_paths and contract.get("telemetry_policy", {}).get("local_input_binding_required"):
            registry = inputs_dir / "manifest.json"
            local_reference = {"path": str(registry), "sha256": workflow.guarded_sha(registry, contract)}
        references = workflow.execution_references(artifacts, bindings, delivery, local_reference)
        workflow.state.write_once(execution, {"producer": "orchestrator", "command": command,
                                                "exit_code": done.returncode, "log": str(log),
                                                **({"check_id": cid, **references} if references else {})}, pinned=True)
        body = {
            "kind": check["kind"], "status": status, "producer": "orchestrator",
            "command": command, "exit_code": done.returncode,
            "environment": check.get("environment") or f"Declared command run from {repo_path}.",
            "data_scope": check.get("data_scope") or DEFAULT_SCOPE,
            "claims": [{"id": cid, "assertion": f"{check.get('verification', cid)} Actual exit {done.returncode}."}],
            "before_manifest": str(before), "after_manifest": str(after),
            "artifact_paths": artifacts, "criterion_id": cid, "execution_record": str(execution), **references,
        }
        if status == "failed":
            body["reason"] = f"Declared command exited {done.returncode}; see {log.name}."
        inp = Path(str(prefix) + "-input.json")
        workflow.state.write_once(inp, body, pinned=True)
        evidence_argv = [sys.executable, "-I", "-B", str(HELPER), "record-evidence", "--contract", contract_path,
                         "--repo", repo, "--file", str(inp), "--out", str(Path(str(prefix) + "-record.json"))]
        binding = workflow.state.controller_binding.current()
        options = {}
        if binding is not None:
            evidence_argv.append("--access-binding-stdin")
            options["input"] = json.dumps(binding)
        rec = run(evidence_argv, **options)
        note = (rec.stdout + rec.stderr).strip().splitlines()[-1:] or [""]
        results[cid] = (done.returncode, note[0])
        if progress is None:
            print(f"{cid}: exit={done.returncode} {note[0]}", flush=True)
        if rec.returncode != 0:
            if summary is not None:
                summary[cid]["reason"] = f"record-evidence refused: {note[0]}"
            raise SystemExit(f"{cid}: record-evidence refused: {note[0]}")
        if summary is not None:
            record_path = Path(str(prefix) + "-record.json")
            record_bytes = workflow.guarded_bytes(record_path, contract)
            record = json.loads(record_bytes)
            if record.get("artifact_hashes", {}).get(str(log)) != summary[cid]["log"]["sha256"]:
                summary[cid]["reason"] = "log changed while recording evidence"
                raise ValueError(f"{cid}: {summary[cid]['reason']}")
            summary[cid]["evidence"] = {"path": str(record_path),
                                        "sha256": hashlib.sha256(record_bytes).hexdigest()}
            summary[cid]["status"] = status
            if status == "failed":
                summary[cid]["reason"] = body["reason"]
            else:
                summary[cid].pop("reason", None)
        if progress is not None:
            progress[cid]["status"] = status
            progress[cid].pop("reason", None)
        if status == "failed" and stop_on_fail:
            break
    if boundary is not None and getattr(boundary, "bound", False):
        boundary.unconfirmed = False
    return results


def summarize_checks(contract, repo, group, wanted, *, empirical_only=False):
    """Prepare status entries without claiming execution or evidence success."""
    checks = group_checks(contract, repo, group, workflow_module())
    identifiers = {item["id"] for item in checks}
    if not wanted <= identifiers:
        raise SystemExit("Unknown check id requested")
    entries = {}
    for check in checks:
        selected = not wanted or check["id"] in wanted
        entry = {"selected": selected, "status": "not-selected", "exit_code": None}
        if selected and (not empirical_only or check.get("kind") == "empirical") and ("argv" in check or (check.get("kind") == "empirical" and "command" in check)):
            entry.update(status="not-run", reason="execution did not complete")
        elif selected:
            action = ("Run the declared command independently and record evidence with record-evidence"
                      if check["kind"] == "empirical" else
                      "Perform the declared inspection independently and record evidence with record-evidence")
            entry.update(status="unsupported", action=action)
        entries[check["id"]] = entry
    return entries


def required_results(contract, repo, wanted):
    gate_results = summarize_checks(contract, repo, "required_gates", wanted)
    selected = {cid for cid, result in gate_results.items() if result["selected"]}
    return selected, gate_results


def run_amended_requirement(contract_path, repo, criterion_id, argv, out_dir, phase_id):
    """Execute one empirical added requirement and preserve its actual execution artifacts."""
    workflow = workflow_module()
    value = workflow.contract(contract_path)
    additions = [item for item in value.get("_fix_amendments", [])
                 if criterion_id in {criterion["id"] for criterion in item["criteria"]}]
    workflow.require(len(additions) == 1 and repo in value["repos"], "Unknown added requirement")
    criterion = workflow.spec(value, repo, criterion_id)
    workflow.require(criterion["kind"] == "empirical", "Requirement check requires empirical criterion")
    workflow.require(isinstance(argv, list) and argv and all(isinstance(x, str) and x for x in argv),
                     "Requirement check needs an argv array")
    root = workflow.guarded_resolve(contract_path, value).parent
    directory = workflow.guarded_resolve(Path(out_dir).absolute(), value)
    workflow.require(directory.is_relative_to(root) and directory != root, "Check output must be run-local")
    workflow.require(not any(directory.is_relative_to(Path(path).resolve()) for path in value["repo_paths"].values()),
                     "Check output cannot be inside source")
    workflow.require(isinstance(phase_id, str) and phase_id and all(c.isalnum() or c in "_.-" for c in phase_id)
                     and phase_id not in {".", ".."}, "Invalid phase ID")
    directory.mkdir(parents=True, exist_ok=False)
    start_path = root / "telemetry" / f"{phase_id}-start.json"
    end_path = root / "telemetry" / f"{phase_id}-end.json"
    record_gate_boundary(workflow, contract_path, start_path, phase_id=phase_id, phase="requirement-check",
                         event="phase-start", repo=repo)
    status = "blocked"
    result_path = directory / "execution-result.json"
    try:
        events = workflow.history(root / repo, value)
        latest = events[-1][2]
        scope = sorted(set(latest["scope"]) | set(latest["source_scope"]))
        before_path, after_path = directory / "before.json", directory / "after.json"
        capture(workflow.state, value["repo_paths"][repo], scope, before_path, latest["excludes"],
                workflow.repo_read_excludes(value, repo), workflow.read_policy(value))
        workflow.fresh(value, repo, str(before_path), scope, latest["excludes"])
        started_state = workflow.state.load(start_path)["fix_checker_state"]
        workflow.state.match_source(workflow.manifest(value, repo, str(before_path)),
                                    workflow.event_manifest(value, repo, latest),
                                    workflow.repo_read_excludes(value, repo))
        dependency_manifests = {}
        dependency_states = {}
        for dependency in sorted(set(criterion["repos"]) - {repo}):
            dep_events = workflow.history(root / dependency, value)
            workflow.require(dep_events, "Missing dependency history")
            dep_path, dep = dep_events[-1][1:]
            dep_scope = sorted(set(dep["scope"]) | set(dep["source_scope"]))
            snapshot = directory / f"dependency-{dependency}.json"
            capture(workflow.state, value["repo_paths"][dependency], dep_scope, snapshot, dep["excludes"],
                    workflow.repo_read_excludes(value, dependency), workflow.read_policy(value))
            workflow.fresh(value, dependency, str(snapshot), dep_scope, dep["excludes"])
            dependency_manifests[dependency] = str(snapshot)
            dependency_states[dependency] = (str(dep_path), workflow.sha(dep_path))
        completed = run(argv, cwd=value["repo_paths"][repo])
        revalidate_controller_contract(workflow, contract_path)
        log_path = directory / "execution.log"
        write_text_once(workflow.state, log_path, checks_module().sanitize(
            (completed.stdout + "\n--- stderr ---\n" + completed.stderr).encode()))
        capture(workflow.state, value["repo_paths"][repo], scope, after_path, latest["excludes"],
                workflow.repo_read_excludes(value, repo), workflow.read_policy(value))
        workflow.state.match_source(workflow.manifest(value, repo, str(before_path)),
                                    workflow.manifest(value, repo, str(after_path)),
                                    workflow.repo_read_excludes(value, repo))
        workflow.state.match_source(workflow.manifest(value, repo, str(after_path)),
                                    workflow.event_manifest(value, repo, latest),
                                    workflow.repo_read_excludes(value, repo))
        current = workflow.contract(contract_path)
        workflow.require([item["sha256"] for item in current.get("_fix_amendments", [])]
                         == [item["sha256"] for item in value["_fix_amendments"]],
                         "Requirements changed during check")
        current_events = workflow.history(root / repo, current)
        workflow.require(current_events and current_events[-1][1].resolve() == Path(started_state["path"]).resolve()
                         and workflow.sha(current_events[-1][1]) == started_state["sha256"],
                         "Repository state changed during check")
        for dependency, snapshot in dependency_manifests.items():
            dep_events = workflow.history(root / dependency, current)
            dep_path, dep = dep_events[-1][1:]
            workflow.require((str(dep_path), workflow.sha(dep_path)) == dependency_states[dependency],
                             "Dependency state changed during check")
            dep_scope = sorted(set(dep["scope"]) | set(dep["source_scope"]))
            workflow.fresh(current, dependency, snapshot, dep_scope, dep["excludes"])
        result = {"schema_version": 2, "run_id": value["run_id"], "repo": repo,
                  "criterion_id": criterion_id, "amendment_sha256": additions[0]["sha256"],
                  "phase_start_path": str(start_path), "phase_start_sha256": workflow.sha(start_path),
                  "command": shlex.join(argv), "exit_code": completed.returncode,
                  "before_manifest": str(before_path), "after_manifest": str(after_path),
                  "artifact_paths": [str(log_path)], "dependency_manifests": dependency_manifests}
        if workflow.state.controller_binding.current() is not None:
            # The phase-end checkpoint seals this independently of the worker
            # journal, so missing journal sidecars cannot imply a legacy run.
            result["controller_binding_required"] = True
        workflow.bind_amended_dependencies(current, repo, result, criterion)
        result["artifact_hashes"] = workflow.seal_files([str(before_path), str(after_path), str(log_path),
                                                         *dependency_manifests.values()], current)
        workflow.state.write_once(result_path, result)
        status = "passed" if completed.returncode == 0 else "failed"
    finally:
        record_gate_boundary(workflow, contract_path, end_path, phase_id=phase_id, phase="requirement-check",
                             event="phase-end", repo=repo, status=status,
                             checkpoint_path=str(result_path) if result_path.exists() else None)
    evidence = {"claims": [{"id": criterion_id, "assertion": criterion["verification"]}],
                "kind": "empirical", "producer": "orchestrator", "status": status,
                "command": result["command"], "exit_code": result["exit_code"],
                "environment": criterion["environment"], "data_scope": criterion["data_scope"],
                "before_manifest": result["before_manifest"], "after_manifest": result["after_manifest"],
                "artifact_paths": result["artifact_paths"], "dependency_manifests": result["dependency_manifests"],
                "amendment_sha256": result["amendment_sha256"], "amended_execution_path": str(result_path)}
    if status != "passed":
        evidence["reason"] = "The requirement check exited with a nonzero status"
    workflow.state.write_once(directory / "evidence-input.json", evidence)
    return status, str(result_path)


def run_recovery_evidence(contract_path, repo, retry_id, finding_id, argv, out_dir, phase_id,
                          assertion, environment, data_scope):
    """Run an empirical finding check inside an open recovery retry."""
    workflow = workflow_module()
    value = workflow.contract(contract_path)
    workflow.require(isinstance(argv, list) and argv and all(isinstance(item, str) and item for item in argv),
                     "Recovery check needs an argv array")
    for label, item in (("assertion", assertion), ("environment", environment), ("data scope", data_scope)):
        workflow.state.text(item, label)
    root = workflow.guarded_resolve(contract_path, value).parent
    directory = workflow.guarded_resolve(Path(out_dir).absolute(), value)
    workflow.require(directory.is_relative_to(root) and directory != root, "Check output must be run-local")
    workflow.require(not any(directory.is_relative_to(Path(path).resolve()) for path in value["repo_paths"].values()),
                     "Check output cannot be inside source")
    workflow.repo_retry_evidence_context(contract_path, value, repo, retry_id, finding_id)
    directory.mkdir(parents=True, exist_ok=False)
    start = root / "telemetry" / f"{phase_id}-start.json"
    end = root / "telemetry" / f"{phase_id}-end.json"
    record_gate_boundary(workflow, contract_path, start, phase_id=phase_id, phase="requirement-check",
                         event="phase-start", repo=repo, recovery_phase_id=retry_id, finding_id=finding_id)
    status = "blocked"
    result_path = directory / "observation.json"
    try:
        latest = workflow.history(root / repo, value)[-1][2]
        scope = sorted(set(latest.get("scope", [])) | set(latest.get("source_scope", [])))
        before, after = directory / "before.json", directory / "after.json"
        capture(workflow.state, value["repo_paths"][repo], scope, before, latest["excludes"],
                workflow.repo_read_excludes(value, repo), workflow.read_policy(value))
        completed = run(argv, cwd=value["repo_paths"][repo])
        revalidate_controller_contract(workflow, contract_path)
        log_path = directory / "execution.log"
        write_text_once(workflow.state, log_path, checks_module().sanitize(
            (completed.stdout + "\n--- stderr ---\n" + completed.stderr).encode()))
        capture(workflow.state, value["repo_paths"][repo], scope, after, latest["excludes"],
                workflow.repo_read_excludes(value, repo), workflow.read_policy(value))
        recorded = workflow.guarded_load(start, value)["recovery_evidence_context"]
        workflow.require(workflow.repo_retry_evidence_context(contract_path, workflow.contract(contract_path),
                          repo, retry_id, finding_id) == recorded, "Recovery evidence context changed")
        for path in (before, after):
            workflow.require(workflow.manifest(value, repo, str(path)) == recorded["repositories"][repo]["source"],
                             "Recovery evidence source changed during execution")
        status = "passed" if completed.returncode == 0 else "failed"
        result = {"schema_version": workflow.VERSION, "run_id": value["run_id"], "repo": repo,
                  "recovery_observation_phase_id": phase_id,
                  "claims": [{"id": finding_id, "assertion": assertion}], "kind": "empirical",
                  "producer": "orchestrator", "status": status, "command": shlex.join(argv),
                  "exit_code": completed.returncode, "environment": environment, "data_scope": data_scope,
                  "before_manifest": str(before), "after_manifest": str(after), "artifact_paths": [str(log_path)]}
        if status != "passed":
            result["reason"] = "The recovery finding check exited with a nonzero status"
        workflow.state.write_once(result_path, result)
    finally:
        record_gate_boundary(workflow, contract_path, end, phase_id=phase_id, phase="requirement-check",
                             event="phase-end", repo=repo, status=status,
                             end_reason="unknown" if status != "passed" else None,
                             checkpoint_path=str(result_path) if result_path.exists() else None,
                             recovery_phase_id=retry_id, finding_id=finding_id)
    workflow.state.write_once(directory / "evidence-input.json", result)
    return status, str(result_path)


def report_required(gate_results, stop_on_fail):
    if stop_on_fail and any(result["status"] == "failed" for result in gate_results.values()):
        for result in gate_results.values():
            if result["status"] == "not-run":
                result["reason"] = "stopped after a failed check"
    for cid, result in gate_results.items():
        print(f"{cid}: {result['status']} exit={result['exit_code']} "
              f"{result.get('action', result.get('reason', ''))}".rstrip(), flush=True)


def gates(contract_path, repo, scope, out_dir, phase_id, ids="", stop_on_fail=False,
          session_id=None, at=None, summary=None, independent_static=False):
    contract = load_contract(contract_path)
    if repo not in contract["repo_paths"]:
        raise SystemExit("Unknown repo")
    workflow = workflow_module()
    wanted = {i for i in ids.split(",") if i}
    checks = contract["required_gates"][repo]
    if independent_static and (wanted or contract.get("autonomy") is None):
        raise ValueError("Independent static gates require an autonomous whole-repository run")
    gate_results = summarize_checks(contract, repo, "required_gates", wanted, empirical_only=independent_static)
    selected = {cid for cid, item in gate_results.items() if item["selected"]}
    if summary is not None:
        summary.update(repo=repo, phase_id=phase_id, phase_status=None,
                       checks=summarize_checks(contract, repo, "required_gates", wanted, empirical_only=independent_static))
    workflow.mark_work_started(contract_path, repo)
    run_dir = Path(contract_path).resolve().parent
    start_path = run_dir / "telemetry" / f"{phase_id}-start.json"
    end_path = run_dir / "telemetry" / f"{phase_id}-end.json"
    record_gate_boundary(workflow, contract_path, start_path, phase_id=phase_id, phase="gates",
                         event="phase-start", repo=repo, session_id=session_id, at=at)
    try:
        if independent_static:
            value = workflow.contract(contract_path)
            events = workflow.history(run_dir / repo, value)
            workflow.require(events and events[-1][2].get("status") in {"reviewed", "reviewed-with-findings"},
                             "Independent static gates require reviewed source")
            previous_path, previous = events[-1][1:]
            state_hash = workflow.guarded_sha(previous_path, value)
            capture_scope = sorted(set(previous.get("scope", [])) | set(previous.get("source_scope", [])))
            current = workflow.fresh(value, repo, previous["source_manifest"], capture_scope, previous.get("excludes", []))
            binding = workflow.check_delivery(value, repo, "required_gates")
            for check in checks:
                if check.get("kind") != "static":
                    continue
                identifier = "auto-static-gates-" + state_hash
                path = run_dir / "static-checks" / repo / identifier / (workflow.state.digest(check["id"]) + "-evidence.json")
                workflow._load_internal("static_check_proof").validate(value, repo, str(path), current, check["id"],
                                                                        delivery=binding)
                reference = workflow.artifact_reference(path, value)
                gate_results[check["id"]] = {"selected": True, "status": "passed", "exit_code": None,
                                              "evidence": reference}
                if summary is not None:
                    summary["checks"][check["id"]] = dict(gate_results[check["id"]])
        runnable = {cid for cid in selected if gate_results[cid]["status"] == "not-run"}
        results = run_group(contract_path, contract, repo, scope, out_dir, "required_gates", runnable, stop_on_fail,
                            progress=gate_results, summary=summary["checks"] if summary is not None else None,
                            empirical_only=independent_static) if runnable or independent_static else {}
        if independent_static:
            current = workflow.fresh(value, repo, previous["source_manifest"], capture_scope, previous.get("excludes", []))
            binding = workflow.check_delivery(value, repo, "required_gates")
            for check in checks:
                if check.get("kind") == "static":
                    reference = gate_results[check["id"]]["evidence"]
                    workflow._load_internal("static_check_proof").validate(value, repo, reference["path"], current,
                                                                            check["id"], delivery=binding)
    except (Exception, SystemExit) as error:
        if independent_static:
            for check in checks:
                if check.get("kind") == "static" and gate_results[check["id"]].get("status") == "passed":
                    gate_results[check["id"]].update(status="unverified", reason="Gate operation did not complete")
                    if summary is not None:
                        summary["checks"][check["id"]] = dict(gate_results[check["id"]])
        report_required(gate_results, stop_on_fail)
        record_gate_boundary(workflow, contract_path, end_path, phase_id=phase_id, phase="gates",
                             event="phase-end", repo=repo, status="blocked",
                             end_reason="unknown", session_id=session_id, gate_results=gate_results)
        if summary is not None:
            summary.update(phase_status="blocked", reason=str(error))
        raise
    report_required(gate_results, stop_on_fail)
    selected_passed = all(gate_results[cid]["status"] == "passed" for cid in selected)
    statuses = {entry["status"] for entry in gate_results.values()}
    phase_status = "failed" if "failed" in statuses else "passed" if statuses == {"passed"} else "blocked"
    record_gate_boundary(workflow, contract_path, end_path, phase_id=phase_id, phase="gates",
                         event="phase-end", repo=repo, status=phase_status, end_reason="done",
                         session_id=session_id, gate_results=gate_results)
    if summary is not None:
        summary["phase_status"] = phase_status
        if stop_on_fail and any(result["status"] == "failed" for result in summary["checks"].values()):
            for entry in summary["checks"].values():
                if entry["status"] == "not-run":
                    entry["reason"] = "stopped after a failed check"
    count = sum(entry["status"] == "passed" for entry in gate_results.values())
    if wanted:
        print(f"gates: {count}/{len(selected)} selected checks passed", flush=True)
    print(f"gates: {count}/{len(checks)} required checks passed; phase {phase_status}", flush=True)
    return results, "passed" if selected_passed else "failed"


def gates_all_repos(contract_path, repos, scope_dir, out_dir, phase_id_template="{repo}-gates-1",
                    ids="", stop_on_fail=False, session_id=None, at=None, summary=None):
    contract = load_contract(contract_path)
    repo_list = (list(contract["repos"]) if repos is None
                 else [r.strip() for r in repos.split(",") if r.strip()])
    unknown = [r for r in repo_list if r not in contract.get("repo_paths", {})]
    if unknown:
        raise SystemExit("Unknown repos: " + ",".join(unknown))
    if "{repo}" not in phase_id_template:
        raise SystemExit("--phase-id-template must contain {repo}")
    scope_dir = Path(scope_dir)
    results = {}
    for repo in repo_list:
        repo_summary = {} if summary is not None else None
        if summary is not None:
            summary["repos"][repo] = repo_summary
        scope = scope_dir / f"{repo}-scope.json"
        if not scope.is_file():
            raise SystemExit(f"Missing scope for {repo}: {scope}")
        phase_id = phase_id_template.format(repo=repo)
        repo_out = Path(out_dir) / repo
        try:
            _, status = gates(contract_path, repo, str(scope), str(repo_out), phase_id,
                              ids, stop_on_fail, session_id, at, repo_summary)
            phase_end = Path(contract_path).resolve().parent / "telemetry" / f"{phase_id}-end.json"
            workflow = workflow_module()
            if workflow.state.controller_binding.current() is not None:
                phase_status = workflow.guarded_load(phase_end, contract)["status"]
            else:
                phase_status = json.loads(phase_end.read_text())["status"]
        except (Exception, SystemExit) as error:
            if repo_summary is not None:
                repo_summary.update(phase_status="blocked", reason=str(error))
            if stop_on_fail:
                raise
            status = "blocked"
            phase_status = "blocked"
        results[repo] = status
        label = f"selected checks {status}" if ids else status
        print(f"gates {repo}: {label}; phase {phase_status}", flush=True)
        if status != "passed" and stop_on_fail:
            break
    passed = sum(1 for value in results.values() if value == "passed")
    overall = "passed" if passed == len(results) else "failed"
    if ids:
        print(f"gates: selected checks passed in {passed}/{len(results)} repos", flush=True)
    else:
        print(f"gates: {passed}/{len(results)} repos passed", flush=True)
    return results, overall


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", nargs="?", choices=("checks", "gates", "amendment-evidence",
                                                       "recovery-evidence", "scenario-observe"), default="checks")
    parser.add_argument("--contract", required=True)
    parser.add_argument("--repo")
    parser.add_argument("--repos", help="Comma-separated repo names for a batched gates run")
    parser.add_argument("--all-repos", action="store_true")
    parser.add_argument("--scope", help="JSON array of source paths (same as the transition scope_path)")
    parser.add_argument("--deliverable-manifest")
    parser.add_argument("--slice")
    parser.add_argument("--schedule")
    parser.add_argument("--scope-dir", help="Directory holding <repo>-scope.json files (default <run>/inputs)")
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--group", choices=["preflight_checks", "pre_review_checks", "required_gates"])
    parser.add_argument("--ids", default="")
    parser.add_argument("--stop-on-fail", action="store_true")
    parser.add_argument("--empirical-only", action="store_true", help="Run only empirical checks")
    parser.add_argument("--independent-static", action="store_true", help="Use bound independent static gate evidence")
    parser.add_argument("--phase-id")
    parser.add_argument("--criterion")
    parser.add_argument("--recovery-phase-id")
    parser.add_argument("--finding-id")
    parser.add_argument("--assertion")
    parser.add_argument("--environment")
    parser.add_argument("--data-scope")
    parser.add_argument("--boundary", choices=("before", "after"))
    parser.add_argument("--argv-json", help="Absolute path to a JSON array of command arguments")
    parser.add_argument("--phase-id-template", default="{repo}-gates-1")
    parser.add_argument("--session-id")
    parser.add_argument("--at")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    args = parser.parse_args()
    binding = workflow_module().state.controller_binding.current()
    if binding is not None and Path(args.contract).absolute() != Path(binding["contract_path"]):
        raise ValueError("Check runner contract differs from controller binding")
    if args.command == "scenario-observe":
        if not args.repo or not args.boundary:
            raise SystemExit("scenario-observe requires --repo and --boundary")
        if any((args.repos, args.all_repos, args.scope, args.deliverable_manifest, args.slice, args.schedule,
                args.scope_dir, args.group, args.ids, args.stop_on_fail, args.phase_id, args.criterion,
                args.recovery_phase_id, args.finding_id, args.assertion, args.environment, args.data_scope,
                args.argv_json, args.session_id, args.at, args.empirical_only, args.independent_static)) or args.phase_id_template != "{repo}-gates-1":
            raise SystemExit("scenario-observe does not accept check, phase or scope options")
        observation, path, digest = observe_scenario(args.contract, args.repo, args.out_dir, args.boundary)
        print(json.dumps({"status": observation["status"], "observation_path": path,
                          "observation_sha256": digest}, ensure_ascii=True))
        sys.exit(0 if observation["status"] == ("reproduced" if args.boundary == "before" else "observed-success") else 1)
    if args.format == "text":
        execute(args)
        return
    if args.command not in {"checks", "gates"}:
        raise SystemExit("--format json is available for checks and gates")
    summary = {"command": args.command, "status": "blocked", "repos": {}}
    error = None
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            execute(args, summary)
        code = 0
    except SystemExit as exc:
        code = exc.code if type(exc.code) is int else 1
        if exc.code is not None and type(exc.code) is not int:
            error = str(exc.code)
    except (ValueError, OSError, KeyError, TypeError) as exc:
        code = 1
        error = str(exc)
    summary["exit_code"] = code
    entries = [entry for repo in summary["repos"].values() for entry in repo.get("checks", {}).values()
               if entry.get("selected")]
    incomplete = any(entry.get("status") in {"not-run", "unsupported", "unverified"} for entry in entries)
    incomplete = incomplete or any(repo.get("phase_status") == "blocked" for repo in summary["repos"].values())
    if code:
        summary["status"] = "failed"
    elif incomplete:
        summary["status"] = "incomplete"
    else:
        summary["status"] = "passed"
    if error:
        summary["reason"] = error
    print(json.dumps(summary, separators=(",", ":"), ensure_ascii=False))
    sys.exit(code)


def execute(args, summary=None):
    if args.independent_static and (args.command != "gates" or not args.repo or args.all_repos or args.repos):
        raise SystemExit("--independent-static requires gates --repo")
    if args.empirical_only and (args.command != "checks" or args.group not in {"preflight_checks", "pre_review_checks"}):
        raise SystemExit("--empirical-only requires preflight or pre-review checks")
    if args.command == "recovery-evidence":
        if not all((args.repo, args.recovery_phase_id, args.finding_id, args.phase_id, args.argv_json,
                    args.assertion, args.environment, args.data_scope)):
            raise SystemExit("recovery-evidence requires repo, recovery phase, finding, phase, argv and context")
        workflow = workflow_module()
        value = workflow.contract(args.contract)
        argv = workflow.guarded_load(workflow.absolute_file(args.argv_json, value), value)
        status, path = run_recovery_evidence(args.contract, args.repo, args.recovery_phase_id, args.finding_id,
                                             argv, args.out_dir, args.phase_id, args.assertion,
                                             args.environment, args.data_scope)
        print(json.dumps({"status": status, "observation_path": path,
                          "evidence_input_path": str(Path(path).parent / "evidence-input.json")}))
        sys.exit(0 if status == "passed" else 1)
    if args.command == "amendment-evidence":
        if not args.repo or not args.criterion or not args.phase_id or not args.argv_json:
            raise SystemExit("amendment-evidence requires --repo, --criterion, --phase-id and --argv-json")
        workflow = workflow_module()
        value = workflow.contract(args.contract)
        argv = workflow.guarded_load(workflow.absolute_file(args.argv_json, value), value)
        status, path = run_amended_requirement(args.contract, args.repo, args.criterion, argv, args.out_dir, args.phase_id)
        print(json.dumps({"status": status, "execution_path": path,
                          "evidence_input_path": str(Path(path).parent / "evidence-input.json")}))
        sys.exit(0 if status == "passed" else 1)
    if args.command == "gates":
        if args.deliverable_manifest or args.slice or args.schedule:
            raise SystemExit("gates uses the reviewed whole-repo deliverable manifest")
        if args.group and args.group != "required_gates":
            raise SystemExit("gates runs required_gates only")
        if args.repo:
            if not args.scope or not args.phase_id:
                raise SystemExit("gates --repo requires --scope and --phase-id")
            repo_summary = {} if summary is not None else None
            if summary is not None:
                summary["repos"][args.repo] = repo_summary
            _, status = gates(args.contract, args.repo, args.scope, args.out_dir, args.phase_id,
                              args.ids, args.stop_on_fail, args.session_id, args.at, repo_summary, args.independent_static)
            sys.exit(0 if status == "passed" else 1)
        if args.all_repos or args.repos:
            run_dir = Path(args.contract).resolve().parent
            scope_dir = args.scope_dir or str(run_dir / "inputs")
            _, status = gates_all_repos(args.contract, args.repos, scope_dir, args.out_dir,
                                        args.phase_id_template, args.ids, args.stop_on_fail,
                                        args.session_id, args.at, summary)
            sys.exit(0 if status == "passed" else 1)
        raise SystemExit("gates requires --repo or --all-repos/--repos")
    if not args.group:
        raise SystemExit("checks requires --group")
    contract = load_contract(args.contract)
    if not args.repo or not args.scope:
        raise SystemExit("checks requires --repo and --scope")
    wanted = {i for i in args.ids.split(",") if i}
    check_summary = None
    if summary is not None:
        check_summary = summarize_checks(contract, args.repo, args.group, wanted, empirical_only=args.empirical_only)
        summary["repos"][args.repo] = {"repo": args.repo, "group": args.group, "checks": check_summary}
    if args.group == "required_gates":
        selected, gate_results = required_results(contract, args.repo, wanted)
        runnable = {cid for cid in selected if gate_results[cid]["status"] == "not-run"}
        try:
            run_group(args.contract, contract, args.repo, args.scope, args.out_dir, args.group,
                      runnable, args.stop_on_fail, deliverable_manifest=args.deliverable_manifest,
                      slice_id=args.slice, schedule=args.schedule, progress=gate_results, summary=check_summary)
        except (Exception, SystemExit):
            report_required(gate_results, args.stop_on_fail)
            raise
        report_required(gate_results, args.stop_on_fail)
        if check_summary is not None:
            for cid, result in gate_results.items():
                if result["status"] == "not-run" and result.get("reason"):
                    check_summary[cid]["reason"] = result["reason"]
        count = sum(result["status"] == "passed" for result in gate_results.values())
        print(f"checks: {count}/{len(selected)} selected checks passed; "
              f"{count}/{len(gate_results)} required checks passed", flush=True)
        sys.exit(0 if all(gate_results[cid]["status"] == "passed" for cid in selected) else 1)
    results = run_group(args.contract, contract, args.repo, args.scope, args.out_dir,
                        args.group, wanted, args.stop_on_fail, deliverable_manifest=args.deliverable_manifest,
                        slice_id=args.slice, schedule=args.schedule, summary=check_summary, empirical_only=args.empirical_only)
    if check_summary is not None and args.stop_on_fail and any(code != 0 for code, _ in results.values()):
        for entry in check_summary.values():
            if entry["status"] == "not-run":
                entry["reason"] = "stopped after a failed check"
    sys.exit(0 if all(code == 0 for code, _ in results.values()) else 1)


def main_with_binding():
    descriptor = os.environ.pop("SHIP_CONTROLLER_BINDING_FD", None)
    if descriptor is None:
        return main()
    if not descriptor.isdecimal() or int(descriptor) < 3:
        raise ValueError("Invalid check runner binding descriptor")
    with os.fdopen(int(descriptor), "rb") as handoff:
        data = handoff.read(1048577)
    if len(data) > 1048576:
        raise ValueError("Check runner binding is too large")
    state = workflow_module().state
    state.configure_helper_binding(json.loads(data))
    binding = state._helper_access_binding
    with state.controller_binding.scope(binding["contract_path"], binding["inherited_policy"], binding["contract_sha256"]):
        return main()


if __name__ == "__main__":
    try:
        main_with_binding()
    except (ValueError, OSError, KeyError, TypeError) as error:
        raise SystemExit(f"Blocked: {error}") from error
