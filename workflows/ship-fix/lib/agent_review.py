"""Publish a read-only reviewer's returned review and static observations."""

import errno
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys


# The helper must be shared even when this file is loaded through multiple aliases.
# Key it by installation path so independently installed snapshots stay isolated.
import _imp

_loader_path = Path(__file__).resolve().with_name("module_loader.py")
_loader_key = "ship_module_loader:" + str(_loader_path)
_imp.acquire_lock()
try:
    _loader = sys.modules.get(_loader_key)
    if _loader is None:
        _loader_spec = importlib.util.spec_from_file_location(_loader_key, _loader_path)
        _loader = importlib.util.module_from_spec(_loader_spec)
        _loader_spec.loader.exec_module(_loader)
        sys.modules[_loader_key] = _loader
finally:
    _imp.release_lock()


def load(name, path):
    return _loader.load(name, path)


HERE = Path(__file__).resolve().parent
agent = load("ship_review_agent", HERE / "agent_operation.py")
response = load("ship_review_response", HERE / "agent_review_response.py")
workflow = load("ship_review_workflow", HERE.parent / "scripts/ship_workflow.py")
journal = agent.operation_journal
HELPER = ".agents/workflows/ship-fix/scripts/ship_state.py"


def publish_once(path, value, *, before_link=None):
    try:
        journal.publish(path, value, before_link=before_link)
    except FileExistsError:
        existing, _ = journal.read(path)
        if existing != value:
            raise ValueError(f"Existing review artifact differs: {path.name}")


def record_evidence(project, contract, repo, source, output, *, autonomous_deadline=False):
    argv = [sys.executable, "-I", "-B", HELPER, "record-evidence", "--contract", str(contract), "--repo", repo,
            "--from-file", str(source), "--out", str(output)]
    options = {}
    if autonomous_deadline:
        argv.append("--autonomous-deadline")
    binding = agent.runtime_access.state.controller_binding.current()
    if binding is not None:
        if binding["contract_sha256"] is None:
            raise ValueError("Evidence helper needs a selected contract hash")
        argv.append("--access-binding-stdin")
        options["input"] = json.dumps(binding)
    completed = subprocess.run(argv, cwd=project, capture_output=True, text=True, errors="replace", **options)
    if completed.returncode:
        existing = (f"[Errno {errno.EEXIST}] {os.strerror(errno.EEXIST)}" in completed.stderr
                    and (" -> " + repr(output.name)) in completed.stderr)
        if not existing:
            raise ValueError("Reviewer evidence recording failed: " + completed.stderr.strip())
        record, _ = journal.read(source)
        expected = workflow.prepare_evidence_record(str(contract), repo, record)
        observed, _ = journal.read(output)
        if expected != observed:
            raise ValueError("Existing reviewer evidence differs from the requested evidence")


def materialize(project_root, contract_path, phase_id, *, before_link=None, lock_deadline=None):
    """Turn an identified read-only reviewer response into validated run-local artifacts."""
    journal.validate_identifier(phase_id)
    project, contract = Path(project_root), Path(contract_path)
    if not project.is_absolute() or not contract.is_absolute() or contract.name != "contract.json":
        raise ValueError("Reviewer materialization requires absolute project and contract paths")
    run = contract.parent
    operations = run / "operations"
    end_path = run / "telemetry" / (phase_id + "-end.json")
    agent.runtime_access.guard(contract, [project, project / HELPER, operations, end_path])
    value = workflow.contract(str(contract))
    end, _ = journal.read(end_path)
    if (not isinstance(end, dict) or end.get("phase") != "review" or end.get("event") != "phase-end"
            or end.get("phase_id") != phase_id or end.get("status") != "passed"
            or end.get("repo") not in value["repos"]):
        raise ValueError("Reviewer phase has no passed boundary")
    start, start_sha256 = journal.read(run / "telemetry" / (phase_id + "-start.json"))
    if (not isinstance(start, dict) or end.get("start_sha256") != start_sha256
            or start.get("event") != "phase-start" or start.get("phase") != "review"
            or any(start.get(key) != end.get(key) for key in ("run_id", "workflow", "repo", "slice_id", "phase_id"))
            or end.get("run_id") != value["run_id"] or end.get("workflow") != value["workflow"]):
        raise ValueError("Reviewer phase start is invalid")
    if (end.get("agent_operation_path") != str(operations / (phase_id + "-task.json"))
            or not workflow.agent_operation_seals(str(contract), value, end)):
        raise ValueError("Reviewer phase has no bound operation evidence")
    task = agent.load_task(operations, phase_id, check_live_role=False)
    if "RESULT_MODE=return" not in task["prompt"]:
        raise ValueError("Reviewer task did not request returned review output")
    observation = agent.inspect(operations, phase_id, recorded_end=end)
    if observation.get("status") not in {"result", "recovered-result"}:
        raise ValueError("Reviewer response is unavailable")
    reviewer = observation["agent"]
    if reviewer.get("status") != "completed" or reviewer.get("session_id") != end.get("agent_id"):
        raise ValueError("Reviewer response identity differs from the phase")
    workflow.require_independent_checker(value, reviewer["session_id"])
    repo, slice_id = end["repo"], end.get("slice_id")
    output_dir = run / "reviews" / repo / phase_id
    envelope = response.decode(reviewer["result"])
    directory = run / repo
    if slice_id is not None:
        workflow.state.relative_path(slice_id)
        directory = directory / "slices" / slice_id
    events = workflow.history(directory, value)
    if not events or events[-1][2].get("status") != "pre-review-passed":
        raise ValueError("Reviewer needs a current pre-review-passed state")
    previous_path, previous = events[-1][1:]
    previous_sha256 = workflow.guarded_sha(previous_path, value)
    prefix = response.bound_prompt_prefix(value, repo, slice_id, previous_path, previous)
    if not task["prompt"].startswith(prefix):
        raise ValueError("Reviewer task lacks the bound repository and source inputs")
    if (workflow.timestamp(previous["at"]) > workflow.timestamp(start["at"])
            or workflow.timestamp(start["at"]) > workflow.timestamp(end["at"])):
        raise ValueError("Reviewer result predates the current state")
    scope = previous.get("touched", []) if slice_id is not None else previous.get("scope", [])
    capture_scope = sorted(set(scope) | set(previous.get("source_scope", [])))
    manifest_path = previous["source_manifest"]
    if slice_id is not None and previous.get("integration_path"):
        capture_scope = sorted(set(capture_scope) | set(workflow.manifest(value, repo, manifest_path)["files"]))
    final = workflow.fresh(value, repo, manifest_path, capture_scope, previous.get("excludes", []))
    bindings = response.bindings(value, repo, start, end, previous_path, previous_sha256, previous, final,
                                 workflow.guarded_sha(contract, value), state=workflow.state,
                                 read_excludes=workflow.repo_read_excludes(value, repo))
    review = response.normalize(envelope, output_dir, phase_id, bindings)
    entries = envelope["static_evidence"]
    agent.runtime_access.guard(contract, [output_dir])
    with workflow.state.open_directory(output_dir, create=True):
        pass
    locks = agent.phase_locks(contract, value, {"repo": repo}, "reviewer")
    fds = journal.acquire_repository_locks(locks, deadline=lock_deadline)
    try:
        latest = workflow.history(directory, value)
        if (not latest or latest[-1][1] != previous_path
                or workflow.guarded_sha(latest[-1][1], value) != previous_sha256):
            raise ValueError("Reviewer state changed before materialization")
        workflow.fresh(value, repo, manifest_path, capture_scope, previous.get("excludes", []))
        for entry in entries:
            identifier = entry["id"]
            inspection = output_dir / ("inspection-" + identifier + ".json")
            evidence_input = output_dir / ("evidence-input-" + identifier + ".json")
            evidence_output = output_dir / ("evidence-" + identifier + ".json")
            agent.runtime_access.guard(contract, [inspection, evidence_input, evidence_output])
            publish_once(inspection, {"assertion": entry["assertion"], "sites": entry["sites"]}, before_link=before_link)
            record = response.evidence_record(entry, manifest_path, output_dir)
            publish_once(evidence_input, record, before_link=before_link)
            record_evidence(project, contract, repo, evidence_input, evidence_output,
                            autonomous_deadline=before_link is not None)
        draft = output_dir / "review-draft.json"
        output = output_dir / "review.json"
        agent.runtime_access.guard(contract, [draft, output])
        publish_once(draft, review, before_link=before_link)
        prior = [event[2]["review_path"] for event in events if event[2].get("status") in {"needs-fix", "reviewed"}
                 and not event[2].get("budget_grant_applied") and not event[2].get("deferral_applied")
                 and not event[2].get("fix_requirement_amendment_applied") and not event[2].get("is_continuation")]
        proof_source = None
        if slice_id is not None and previous.get("pre_review_source_manifest"):
            repo_events = workflow.history(run / repo, value)
            if not repo_events or repo_events[0][2].get("status") != "initialized":
                raise ValueError("Slice review requires initialized repository scope")
            initial = repo_events[0][2]
            proof_source = workflow.fresh(value, repo, previous["pre_review_source_manifest"],
                sorted(set(scope) | set(initial.get("source_scope", []))), initial.get("excludes", []))
        checked, _ = workflow.review(value, repo, str(draft), final, scope, prior, str(run),
                                     previous.get("artifact_hashes", {}), proof_source=proof_source)
        schedule = value.get("slice_schedules", {}).get(repo, {}).get("path") if slice_id is not None else None
        slice_item = workflow.selected_slice(value, repo, slice_id, schedule)
        delivery, _ = workflow.deliverable_binding(value, repo, previous.get("deliverable_manifest_path"),
                                                   slice_item=slice_item)
        if delivery is not None:
            workflow.match_delivery_reference(checked, delivery)
        workflow.fresh(value, repo, manifest_path, capture_scope, previous.get("excludes", []))
        latest = workflow.history(directory, value)
        if not latest or latest[-1][1] != previous_path or workflow.guarded_sha(latest[-1][1], value) != previous_sha256:
            raise ValueError("Reviewer state changed during materialization")
        publish_once(output, review, before_link=before_link)
    finally:
        for fd in reversed(fds):
            os.close(fd)
    return {"review_path": str(output), "status": "needs-fix" if review.get("findings") else "reviewed"}
