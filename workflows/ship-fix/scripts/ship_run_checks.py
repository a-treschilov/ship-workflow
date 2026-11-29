#!/usr/bin/env python3
"""Run contract-declared checks as the orchestrator and record them as bound evidence.

Usage:
  python3 -I -B ship_run_checks.py --contract C --repo R --scope SCOPE_JSON --out-dir DIR \
      --group {preflight_checks,pre_review_checks,required_gates} [--ids a,b] [--stop-on-fail]
  python3 -I -B ship_run_checks.py gates --contract C --repo R --scope SCOPE_JSON \
      --out-dir DIR --phase-id ID [--ids a,b] [--stop-on-fail]

`gates` runs the required_gates group and wraps it with phase-start/phase-end telemetry.

For each check that has an `argv` in the contract group this script:
  1. captures the source manifest before (helper `capture`, same scope the transition will use),
  2. runs the argv exactly as declared (no shell re-expansion), saving stdout/stderr and the real exit code,
  3. captures the manifest after,
  4. writes the evidence input (producer=orchestrator, claim = check id, command = shlex.join(argv)),
  5. calls the helper `record-evidence`, preserving failed results as `status: failed` with a `reason`.

It never decides success semantics: the exit code of the declared command is the result. Probes that guard shared
resources (for example a preflight check that exits non-zero when a scratch DB is busy) therefore bind real
immediately-before-run observations to the run. Existing outputs are never overwritten (write-once).
"""
import argparse
import fcntl
import importlib.util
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
    return subprocess.run(argv, capture_output=True, text=True, **kwargs)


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


def checks_module():
    spec = importlib.util.spec_from_file_location("run_checks_checks", HELPER.with_name("ship_checks.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write_text_once(state, path, text):
    with state.open_directory(path.parent, create=True) as directory:
        fd = os.open(path.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o666, dir_fd=directory)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)


def run_group(contract_path, contract, repo, scope, out_dir, group, wanted, stop_on_fail, *,
              deliverable_manifest=None, slice_id=None, schedule=None, progress=None):
    repo_path = contract["repo_paths"][repo]
    workflow = workflow_module()
    if contract.get("external_stores") or workflow.staged_deliverables(contract, repo) or deliverable_manifest:
        contract = workflow.contract(contract_path)
    item = workflow.selected_slice(contract, repo, slice_id, schedule)
    read_excludes = workflow.repo_read_excludes(contract, repo)
    policies = workflow.read_policy(contract)
    workflow.state.guard_excluded_paths(Path(out_dir).absolute(), policies)
    source_scope = workflow.scope_input(Path(scope).absolute(), contract)
    checks = [c for c in contract[group][repo] if "argv" in c
              and (c["id"] in wanted or (not wanted and progress is None))]
    if wanted and {c["id"] for c in checks} != wanted:
        raise SystemExit("Unknown or non-argv check id requested")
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
        marker = out_dir / f"{cid}.exit"
        if marker.exists():
            raise SystemExit(f"{cid}: output already exists in {out_dir}; use a new --out-dir (write-once)")
        before, after = out_dir / f"{cid}-before.json", out_dir / f"{cid}-after.json"
        log = out_dir / f"{cid}.log"
        capture(workflow.state, repo_path, scope_paths, before, exclusions, read_excludes, policies)
        inputs, observed = workflow.before_check_inputs(contract, repo, check, out_dir / f"{cid}-inputs",
                                                        pinned_out_dir=out_dir / f"{cid}-inputs")
        done = run(check["argv"], cwd=repo_path)
        if progress is not None:
            progress[cid].update(status="unverified", exit_code=done.returncode,
                                 reason="execution completed; evidence recording did not complete")
        write_text_once(workflow.state, log, sanitize((done.stdout + "\n--- stderr ---\n" + done.stderr).encode()))
        write_text_once(workflow.state, marker, f"{done.returncode}\n")
        inputs, bindings = workflow.after_check_inputs(contract, check, inputs, observed)
        workflow.require(delivery == workflow.check_delivery(contract, repo, group, deliverable_manifest, slice_item=item),
                         "Deliverable version changed during execution")
        capture(workflow.state, repo_path, scope_paths, after, exclusions, read_excludes, policies)
        status = "passed" if done.returncode == 0 else "failed"
        execution = out_dir / f"{cid}-execution.json"
        artifacts = [str(log), str(marker), str(execution), *inputs]
        references = workflow.execution_references(artifacts, bindings, delivery)
        workflow.state.write_once(execution, {"producer": "orchestrator", "command": shlex.join(check["argv"]),
                                                "exit_code": done.returncode, "log": str(log),
                                                **({"check_id": cid, **references} if references else {})}, pinned=True)
        body = {
            "kind": check["kind"], "status": status, "producer": "orchestrator",
            "command": shlex.join(check["argv"]), "exit_code": done.returncode,
            "environment": check.get("environment") or f"Declared command run from {repo_path}.",
            "data_scope": check.get("data_scope") or DEFAULT_SCOPE,
            "claims": [{"id": cid, "assertion": f"{check.get('verification', cid)} Actual exit {done.returncode}."}],
            "before_manifest": str(before), "after_manifest": str(after),
            "artifact_paths": artifacts, "criterion_id": cid, "execution_record": str(execution), **references,
        }
        if status == "failed":
            body["reason"] = f"Declared command exited {done.returncode}; see {log.name}."
        inp = out_dir / f"{cid}-input.json"
        workflow.state.write_once(inp, body, pinned=True)
        rec = run([sys.executable, "-I", "-B", str(HELPER), "record-evidence", "--contract", contract_path,
                   "--repo", repo, "--file", str(inp), "--out", str(out_dir / f"{cid}-record.json")])
        note = (rec.stdout + rec.stderr).strip().splitlines()[-1:] or [""]
        results[cid] = (done.returncode, note[0])
        if progress is None:
            print(f"{cid}: exit={done.returncode} {note[0]}", flush=True)
        if rec.returncode != 0:
            raise SystemExit(f"{cid}: record-evidence refused: {note[0]}")
        if progress is not None:
            progress[cid]["status"] = status
            progress[cid].pop("reason", None)
        if status == "failed" and stop_on_fail:
            break
    return results


def required_results(contract, repo, wanted):
    checks = contract["required_gates"][repo]
    available = {check["id"] for check in checks}
    if not wanted <= available:
        raise SystemExit("Unknown check id requested")
    selected = wanted or available
    gate_results = {}
    for check in checks:
        cid = check["id"]
        entry = {"selected": cid in selected, "status": "not-selected", "exit_code": None}
        if cid in selected:
            if "argv" in check:
                entry.update(status="not-run", reason="execution did not complete")
            else:
                action = ("Run the declared command independently and record evidence with record-evidence"
                          if check["kind"] == "empirical" else
                          "Perform the declared inspection independently and record evidence with record-evidence")
                entry.update(status="unsupported", action=action)
        gate_results[cid] = entry
    return selected, gate_results


def report_required(gate_results, stop_on_fail):
    if stop_on_fail and any(result["status"] == "failed" for result in gate_results.values()):
        for result in gate_results.values():
            if result["status"] == "not-run":
                result["reason"] = "stopped after a failed check"
    for cid, result in gate_results.items():
        print(f"{cid}: {result['status']} exit={result['exit_code']} "
              f"{result.get('action', result.get('reason', ''))}".rstrip(), flush=True)


def gates(contract_path, repo, scope, out_dir, phase_id, ids="", stop_on_fail=False,
          session_id=None, at=None):
    contract = json.loads(Path(contract_path).read_text())
    if repo not in contract["repo_paths"]:
        raise SystemExit("Unknown repo")
    workflow = workflow_module()
    wanted = {i for i in ids.split(",") if i}
    checks = contract["required_gates"][repo]
    selected, gate_results = required_results(contract, repo, wanted)
    workflow.mark_work_started(contract_path, repo)
    run_dir = Path(contract_path).resolve().parent
    start_path = run_dir / "telemetry" / f"{phase_id}-start.json"
    end_path = run_dir / "telemetry" / f"{phase_id}-end.json"
    record_gate_boundary(workflow, contract_path, start_path, phase_id=phase_id, phase="gates",
                         event="phase-start", repo=repo, session_id=session_id, at=at)
    try:
        runnable = {cid for cid in selected if gate_results[cid]["status"] == "not-run"}
        results = run_group(contract_path, contract, repo, scope, out_dir, "required_gates", runnable, stop_on_fail,
                            progress=gate_results) if runnable else {}
    except (Exception, SystemExit):
        report_required(gate_results, stop_on_fail)
        record_gate_boundary(workflow, contract_path, end_path, phase_id=phase_id, phase="gates",
                             event="phase-end", repo=repo, status="blocked",
                             end_reason="unknown", session_id=session_id, gate_results=gate_results)
        raise
    report_required(gate_results, stop_on_fail)
    selected_passed = all(gate_results[cid]["status"] == "passed" for cid in selected)
    statuses = {entry["status"] for entry in gate_results.values()}
    phase_status = "failed" if "failed" in statuses else "passed" if statuses == {"passed"} else "blocked"
    record_gate_boundary(workflow, contract_path, end_path, phase_id=phase_id, phase="gates",
                         event="phase-end", repo=repo, status=phase_status, end_reason="done",
                         session_id=session_id, gate_results=gate_results)
    count = sum(entry["status"] == "passed" for entry in gate_results.values())
    if wanted:
        print(f"gates: {count}/{len(selected)} selected checks passed", flush=True)
    print(f"gates: {count}/{len(checks)} required checks passed; phase {phase_status}", flush=True)
    return results, "passed" if selected_passed else "failed"


def gates_all_repos(contract_path, repos, scope_dir, out_dir, phase_id_template="{repo}-gates-1",
                    ids="", stop_on_fail=False, session_id=None, at=None):
    contract = json.loads(Path(contract_path).read_text())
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
        scope = scope_dir / f"{repo}-scope.json"
        if not scope.is_file():
            raise SystemExit(f"Missing scope for {repo}: {scope}")
        phase_id = phase_id_template.format(repo=repo)
        repo_out = Path(out_dir) / repo
        try:
            _, status = gates(contract_path, repo, str(scope), str(repo_out), phase_id,
                              ids, stop_on_fail, session_id, at)
            phase_end = Path(contract_path).resolve().parent / "telemetry" / f"{phase_id}-end.json"
            phase_status = json.loads(phase_end.read_text())["status"]
        except (Exception, SystemExit):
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
    parser.add_argument("command", nargs="?", choices=("checks", "gates"), default="checks")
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
    parser.add_argument("--phase-id")
    parser.add_argument("--phase-id-template", default="{repo}-gates-1")
    parser.add_argument("--session-id")
    parser.add_argument("--at")
    args = parser.parse_args()
    if args.command == "gates":
        if args.deliverable_manifest or args.slice or args.schedule:
            raise SystemExit("gates uses the reviewed whole-repo deliverable manifest")
        if args.group and args.group != "required_gates":
            raise SystemExit("gates runs required_gates only")
        if args.repo:
            if not args.scope or not args.phase_id:
                raise SystemExit("gates --repo requires --scope and --phase-id")
            _, status = gates(args.contract, args.repo, args.scope, args.out_dir, args.phase_id,
                              args.ids, args.stop_on_fail, args.session_id, args.at)
            sys.exit(0 if status == "passed" else 1)
        if args.all_repos or args.repos:
            run_dir = Path(args.contract).resolve().parent
            scope_dir = args.scope_dir or str(run_dir / "inputs")
            _, status = gates_all_repos(args.contract, args.repos, scope_dir, args.out_dir,
                                        args.phase_id_template, args.ids, args.stop_on_fail,
                                        args.session_id, args.at)
            sys.exit(0 if status == "passed" else 1)
        raise SystemExit("gates requires --repo or --all-repos/--repos")
    if not args.group:
        raise SystemExit("checks requires --group")
    contract = json.loads(Path(args.contract).read_text())
    if not args.repo or not args.scope:
        raise SystemExit("checks requires --repo and --scope")
    wanted = {i for i in args.ids.split(",") if i}
    if args.group == "required_gates":
        selected, gate_results = required_results(contract, args.repo, wanted)
        runnable = {cid for cid in selected if gate_results[cid]["status"] == "not-run"}
        try:
            run_group(args.contract, contract, args.repo, args.scope, args.out_dir, args.group,
                      runnable, args.stop_on_fail, deliverable_manifest=args.deliverable_manifest,
                      slice_id=args.slice, schedule=args.schedule, progress=gate_results)
        except (Exception, SystemExit):
            report_required(gate_results, args.stop_on_fail)
            raise
        report_required(gate_results, args.stop_on_fail)
        count = sum(result["status"] == "passed" for result in gate_results.values())
        print(f"checks: {count}/{len(selected)} selected checks passed; "
              f"{count}/{len(gate_results)} required checks passed", flush=True)
        sys.exit(0 if all(gate_results[cid]["status"] == "passed" for cid in selected) else 1)
    results = run_group(args.contract, contract, args.repo, args.scope, args.out_dir,
                        args.group, wanted, args.stop_on_fail, deliverable_manifest=args.deliverable_manifest,
                        slice_id=args.slice, schedule=args.schedule)
    sys.exit(0 if all(code == 0 for code, _ in results.values()) else 1)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, KeyError, TypeError) as error:
        raise SystemExit(f"Blocked: {error}") from error
