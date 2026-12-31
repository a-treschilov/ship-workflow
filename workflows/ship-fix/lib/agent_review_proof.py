"""Bind a materialized review to the independent reviewer's recorded response."""

import importlib.util
import hashlib
from pathlib import Path
import re
from typing import Any, NamedTuple


def load(name):
    spec = importlib.util.spec_from_file_location("ship_review_proof_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


agent = load("agent_operation")
response = load("agent_review_response")


class ReviewProofAccess(NamedTuple):
    absolute_file: Any
    agent_operation_seals: Any
    event_manifest: Any
    guard_path: Any
    guarded_load: Any
    guarded_sha: Any
    history: Any
    repo_read_excludes: Any
    require: Any
    require_independent_checker: Any
    state: Any
    timestamp: Any


def prior_retired_paths(contract, value, repo, identifier, previous_hash, *, access, slice_id=None, final_start=None, live=True):
    """Revalidate and seal read-only attempts retired before the accepted review."""
    prefix = ("auto-slice-review-" if slice_id is not None else "auto-review-") + previous_hash
    matched = re.fullmatch(re.escape(prefix) + r"-retry-([1-9][0-9]*)", identifier)
    if not matched:
        return []
    count = int(matched.group(1))
    technical_limit = value.get("autonomy", {}).get("technical_retries", 0)
    recovery_limit = value.get("autonomy", {}).get("recovery_retries", 0) if slice_id is None else 0
    access.require(count <= technical_limit + recovery_limit,
                   "Review retry budget exceeded")
    retry = load("agent_preintent_retry")
    operations = Path(contract).parent / "operations"
    sealed = []
    if slice_id is None and count > technical_limit:
        access.require(final_start is not None, "Review recovery lacks a final phase")
        access.guard_path(Path(__file__).with_name("reviewer_recovery_proof.py"), value)
        sealed.extend(load("reviewer_recovery_proof").require_chain(contract, value, repo, previous_hash, identifier,
            final_start["at"], timestamp=access.timestamp, require=access.require, guard_path=access.guard_path))
    for number in range(count):
        prior = prefix if number == 0 else prefix + "-retry-" + str(number)
        paths = retry.paths(contract, prior)
        access.guard_path(paths[0], value)
        with agent.operation_journal.open_directory(operations) as directory:
            exists = agent.operation_journal.exists_at(directory, paths[0].name)
        if exists:
            access.guard_path(operations / (prior + "-role.json"), value)
            retry.validate(contract, value, repo, prior, previous_hash, workflow=access,
                           journal=agent.operation_journal, agent=agent, slice_id=slice_id,
                           live=live and number < technical_limit)
            sealed.extend(map(str, paths))
        if number >= technical_limit:
            access.require(exists and final_start is not None, "Review recovery lacks a retired launch")
    return sealed


def validate(value, repo, review_path, review, run_root, final, *, access):
    identifier = review.get("agent_review_phase_id")
    access.require(isinstance(identifier, str) and re.fullmatch(r"[A-Za-z0-9_-]+", identifier),
                   "Invalid reviewer phase ID")
    root = Path(run_root)
    contract = Path(value["_contract_path"])
    access.require(root == contract.parent, "Reviewer run root differs from the contract")
    output_dir = root / "reviews" / repo / identifier
    access.require(Path(review_path) in {output_dir / "review-draft.json", output_dir / "review.json"},
                   "Reviewer result has an unexpected path")
    directory = root / "operations"
    start_path = root / "telemetry" / (identifier + "-start.json")
    end_path = root / "telemetry" / (identifier + "-end.json")
    start = access.guarded_load(access.absolute_file(start_path, value), value)
    end = access.guarded_load(access.absolute_file(end_path, value), value)
    access.require(isinstance(start, dict) and isinstance(end, dict)
                   and start.get("event") == "phase-start" and end.get("event") == "phase-end"
                   and start.get("phase") == end.get("phase") == "review"
                   and start.get("phase_id") == end.get("phase_id") == identifier
                   and start.get("repo") == end.get("repo") == repo
                   and start.get("run_id") == end.get("run_id") == value["run_id"]
                   and start.get("workflow") == end.get("workflow") == value["workflow"]
                   and start.get("slice_id") == end.get("slice_id")
                   and start.get("session_id") == end.get("session_id")
                   and end.get("status") == "passed" and end.get("start_sha256") == access.guarded_sha(start_path, value),
                   "Reviewer phase binding mismatch")
    operation_paths = access.agent_operation_seals(str(contract), value, end)
    access.require(bool(operation_paths), "Reviewer phase lacks operation evidence")
    task_path = directory / (identifier + "-task.json")
    raw_task = access.guarded_load(access.absolute_file(task_path, value), value)
    access.require(isinstance(raw_task, dict) and isinstance(raw_task.get("argv"), list)
                   and raw_task["argv"] and isinstance(raw_task["argv"][0], str)
                   and isinstance(raw_task.get("locks"), list), "Invalid recorded reviewer task")
    guarded = [directory, Path("/tmp"), *[directory / (identifier + suffix) for suffix in
               (".lock", "-process.json", "-process-end.json")], raw_task.get("cwd"),
               raw_task.get("role_snapshot_path"), raw_task.get("phase_start_path"), value["repo_paths"][repo]]
    for lock in raw_task["locks"]:
        access.require(isinstance(lock, dict) and isinstance(lock.get("path"), str), "Invalid recorded reviewer lock")
        guarded.append(lock["path"])
    for path in guarded:
        access.require(isinstance(path, (str, Path)) and Path(path).is_absolute(), "Invalid recorded reviewer path")
        access.guard_path(path, value)
    task = agent.load_task(directory, identifier, check_live_role=False)
    declaration, _ = agent.operation_journal.read(directory / (identifier + "-dispatch.json"))
    agent.validate_dispatch(task, declaration, start)
    access.require("RESULT_MODE=return" in task["prompt"], "Reviewer task did not request returned output")
    observation = agent.inspect(directory, identifier, recorded_end=end)
    access.require(observation.get("status") in {"result", "recovered-result"}, "Reviewer response is unavailable")
    reviewer = observation["agent"]
    access.require(reviewer.get("status") == "completed" and reviewer.get("session_id") == end.get("agent_id"),
                   "Reviewer response identity mismatch")
    access.require_independent_checker(value, reviewer["session_id"])
    envelope = response.decode(reviewer["result"])
    directory_state = root / repo
    if start.get("slice_id") is not None:
        access.state.relative_path(start["slice_id"])
        directory_state = directory_state / "slices" / start["slice_id"]
    events = access.history(directory_state, value)
    access.require(events and events[-1][2].get("status") == "pre-review-passed",
                   "Reviewer phase needs a current pre-review state")
    previous_path, previous = events[-1][1:]
    access.require(task["prompt"].startswith(response.bound_prompt_prefix(value, repo, start.get("slice_id"),
                                                                         previous_path, previous)),
                   "Reviewer task lacks the bound repository and source inputs")
    access.require(access.timestamp(previous["at"]) <= access.timestamp(start["at"]) <= access.timestamp(end["at"]),
                   "Reviewer phase predates the current source state")
    manifest_path = previous["source_manifest"]
    bindings = response.bindings(value, repo, start, end, previous_path, access.guarded_sha(previous_path, value),
                                 previous, final, access.guarded_sha(contract, value), state=access.state,
                                 read_excludes=access.repo_read_excludes(value, repo))
    normalized = response.normalize(envelope, output_dir, identifier, bindings)
    access.require(normalized == review, "Review differs from the recorded reviewer response")
    evidence_paths = []
    for entry in envelope["static_evidence"]:
        inspection = output_dir / ("inspection-" + entry["id"] + ".json")
        input_path = output_dir / ("evidence-input-" + entry["id"] + ".json")
        output_path = output_dir / ("evidence-" + entry["id"] + ".json")
        inspection_data = access.guarded_load(access.absolute_file(inspection, value), value)
        input_data = access.guarded_load(access.absolute_file(input_path, value), value)
        evidence = access.guarded_load(access.absolute_file(output_path, value), value)
        expected = response.evidence_record(entry, manifest_path, output_dir)
        access.require(inspection_data == {"assertion": entry["assertion"], "sites": entry["sites"]}
                       and input_data == expected and isinstance(evidence, dict)
                       and all(evidence.get(key) == item for key, item in expected.items()),
                       "Reviewer static observation differs from the recorded response")
        evidence_paths += [str(inspection), str(input_path), str(output_path)]
    prior = prior_retired_paths(contract, value, repo, identifier, access.guarded_sha(previous_path, value),
                                access=access, slice_id=start.get("slice_id"), final_start=start)
    return [str(start_path), str(end_path), *operation_paths, *evidence_paths, *prior]


def audit_recorded(contract_path, value, repo, slice_id, events, index, *, access):
    """Audit a recorded returned review using its sealed historical observations."""
    event = events[index][2]
    if (event.get("status") not in {"needs-fix", "reviewed"} or event.get("budget_grant_applied")
            or event.get("deferral_applied") or event.get("fix_requirement_amendment_applied")
            or event.get("is_continuation")):
        return
    identifier = event.get("agent_review_phase_id")
    if identifier is None:
        access.require(not value.get("telemetry_policy", {}).get("agent_review_required"),
                       "Historical review lacks its required agent operation")
        return
    path = access.absolute_file(event.get("review_path"), value)
    review = access.guarded_load(path, value)
    access.require(isinstance(review, dict) and review.get("agent_review_phase_id") == identifier,
                   "Historical review and agent operation differ")
    access.require(isinstance(identifier, str) and re.fullmatch(r"[A-Za-z0-9_-]+", identifier) and index > 0,
                   "Invalid historical reviewer phase")
    root = Path(contract_path).parent
    output_dir = root / "reviews" / repo / identifier
    access.require(Path(path) == output_dir / "review.json", "Historical review path differs from its operation")
    start_path = root / "telemetry" / (identifier + "-start.json")
    end_path = root / "telemetry" / (identifier + "-end.json")
    start = access.guarded_load(access.absolute_file(start_path, value), value)
    end = access.guarded_load(access.absolute_file(end_path, value), value)
    access.require(isinstance(start, dict) and isinstance(end, dict)
                   and start.get("event") == "phase-start" and end.get("event") == "phase-end"
                   and start.get("phase") == end.get("phase") == "review"
                   and start.get("phase_id") == end.get("phase_id") == identifier
                   and start.get("repo") == end.get("repo") == repo
                   and start.get("slice_id") == end.get("slice_id") == slice_id
                   and start.get("run_id") == end.get("run_id") == value["run_id"]
                   and start.get("workflow") == end.get("workflow") == value["workflow"]
                   and start.get("session_id") == end.get("session_id")
                   and end.get("status") == "passed" and end.get("start_sha256") == access.guarded_sha(start_path, value),
                   "Historical reviewer phase binding mismatch")
    paths = access.agent_operation_seals(str(contract_path), value, end)
    access.require(bool(paths), "Historical reviewer phase lacks operation evidence")
    previous_path, previous = events[index - 1][1:]
    access.require(previous.get("status") == "pre-review-passed", "Historical reviewer predecessor is invalid")
    final = access.event_manifest(value, repo, event)
    bindings = response.bindings(value, repo, start, end, previous_path, access.guarded_sha(previous_path, value),
                                 previous, final, access.guarded_sha(contract_path, value), state=access.state,
                                 read_excludes=access.repo_read_excludes(value, repo))
    directory = root / "operations"
    task_path = directory / (identifier + "-task.json")
    dispatch_path = directory / (identifier + "-dispatch.json")
    intent_path = directory / (identifier + "-intent.json")
    stdout_path = directory / (identifier + "-stdout")
    task = access.guarded_load(access.absolute_file(task_path, value), value)
    declaration = access.guarded_load(access.absolute_file(dispatch_path, value), value)
    intent = access.guarded_load(access.absolute_file(intent_path, value), value)
    snapshot_path = directory / (identifier + "-role.json")
    snapshot = access.guarded_load(access.absolute_file(snapshot_path, value), value)
    access.require(isinstance(task, dict) and isinstance(intent, dict) and task.get("role") == "reviewer"
                   and task.get("phase_start_path") == str(start_path)
                   and task.get("phase_start_sha256") == access.guarded_sha(start_path, value)
                   and task.get("contract_sha256") == access.guarded_sha(contract_path, value)
                   and task.get("host") in {"codex", "claude"} and isinstance(task.get("prompt"), str)
                   and "RESULT_MODE=return" in task["prompt"] and intent.get("argv") == task.get("argv")
                   and intent.get("cwd") == task.get("cwd") and intent.get("locks") == task.get("locks")
                   and intent.get("policy_contract") == str(contract_path)
                   and intent.get("stdin_sha256") == hashlib.sha256(task["prompt"].encode()).hexdigest(),
                   "Historical reviewer task binding mismatch")
    access.require(isinstance(snapshot, dict) and isinstance(snapshot.get("content"), str)
                   and snapshot.get("schema_version") == 1 and snapshot.get("sha256") == task.get("role_sha256")
                   and hashlib.sha256(snapshot["content"].encode()).hexdigest() == task.get("role_sha256"),
                   "Historical reviewer role snapshot mismatch")
    agent.validate_dispatch(task, declaration, start)
    access.require(task["prompt"].startswith(response.bound_prompt_prefix(value, repo, slice_id,
                                                                         previous_path, previous)),
                   "Historical reviewer task lacks bound source inputs")
    result_path = directory / (identifier + "-result.json")
    stderr_path = directory / (identifier + "-stderr")
    if str(result_path) in paths:
        process = access.guarded_load(access.absolute_file(result_path, value), value)
        access.require(isinstance(process, dict) and process.get("id") == identifier
                       and process.get("intent_sha256") == access.guarded_sha(intent_path, value)
                       and process.get("exit_code") == 0
                       and process.get("stdout_sha256") == end["agent_operation_artifact_hashes"][str(stdout_path)]
                       and process.get("stderr_sha256") == end["agent_operation_artifact_hashes"][str(stderr_path)],
                       "Historical reviewer process result mismatch")
    else:
        process_path = directory / (identifier + "-process.json")
        process_end_path = directory / (identifier + "-process-end.json")
        process = access.guarded_load(access.absolute_file(process_path, value), value)
        process_end = access.guarded_load(access.absolute_file(process_end_path, value), value)
        access.require(isinstance(process, dict) and isinstance(process_end, dict)
                       and process.get("id") == process_end.get("id") == identifier
                       and process.get("intent_sha256") == access.guarded_sha(intent_path, value)
                       and process.get("group") == process_end.get("group")
                       and process_end.get("start_sha256") == access.guarded_sha(process_path, value)
                       and process_end.get("stdout_sha256") == end["agent_operation_artifact_hashes"][str(stdout_path)]
                       and process_end.get("stderr_sha256") == end["agent_operation_artifact_hashes"][str(stderr_path)],
                       "Historical recovered reviewer result mismatch")
    access.guard_path(stdout_path, value)
    with access.state.capture_open(stdout_path) as handle:
        content = handle.read()
    access.require(hashlib.sha256(content).hexdigest() == end["agent_operation_artifact_hashes"][str(stdout_path)],
                   "Historical reviewer output changed")
    parser = agent.agent_result.codex_result if task["host"] == "codex" else agent.agent_result.claude_result
    observed = parser(content.decode("utf-8"))
    access.require(observed.get("status") == "completed" and observed.get("session_id") == end.get("agent_id"),
                   "Historical reviewer identity mismatch")
    access.require(task.get("session_id") is None or task["session_id"] == observed["session_id"],
                   "Historical reviewer continuation identity mismatch")
    envelope = response.decode(observed["result"])
    access.require(response.normalize(envelope, output_dir, identifier, bindings) == review,
                   "Historical review differs from the recorded reviewer response")
    required = {str(start_path), str(end_path), *paths}
    required.update(prior_retired_paths(contract_path, value, repo, identifier,
                                        access.guarded_sha(previous_path, value), access=access, slice_id=slice_id,
                                        final_start=start, live=False))
    for entry in envelope["static_evidence"]:
        inspection = output_dir / ("inspection-" + entry["id"] + ".json")
        input_path = output_dir / ("evidence-input-" + entry["id"] + ".json")
        evidence_path = output_dir / ("evidence-" + entry["id"] + ".json")
        inspection_data = access.guarded_load(access.absolute_file(inspection, value), value)
        input_data = access.guarded_load(access.absolute_file(input_path, value), value)
        evidence = access.guarded_load(access.absolute_file(evidence_path, value), value)
        expected = response.evidence_record(entry, previous["source_manifest"], output_dir)
        access.require(inspection_data == {"assertion": entry["assertion"], "sites": entry["sites"]}
                       and input_data == expected and isinstance(evidence, dict)
                       and all(evidence.get(key) == item for key, item in expected.items()),
                       "Historical reviewer observation differs from its response")
        required.update((str(inspection), str(input_path), str(evidence_path)))
    access.require(required <= set(event.get("artifact_hashes", {})), "Historical reviewer evidence is not sealed")
