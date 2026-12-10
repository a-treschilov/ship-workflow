"""Bind technical slice-author retries to immutable predecessor operations."""

import importlib.util
from pathlib import Path


def load(name):
    spec = importlib.util.spec_from_file_location("ship_slice_retry_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


binding = load("slice_author_binding")
agent = load("agent_operation")
classifier = load("agent_implementation_retry")
response = load("agent_implementation_result")
adoption = load("slice_adoption_proof")


def base_identifier(value, repo, slice_id, ready, schedule_sha256, *, state):
    identity = state.digest({"repo": repo, "slice_id": slice_id, "ready_state": ready,
                             "schedule_sha256": schedule_sha256})
    return "auto-slice-implement-" + identity


def identifier(base, number):
    return base if number == 0 else base + "-retry-" + str(number)


def decision_path(contract, repo, slice_id, phase_id):
    return Path(contract).parent / repo / "slices" / slice_id / "author" / phase_id / "retry-decision.json"


def allowed_paths(decision):
    paths = list(decision.get("touched", []))
    paths.extend(decision.get("allowed_touched", []))
    reconciliation = decision.get("reconciliation")
    if isinstance(reconciliation, dict):
        paths.extend(reconciliation.get("unowned_paths", []))
    return sorted(set(paths))


def validate_chain(contract_path, value, repo, slice_id, base, count, at, *, workflow, final_touched=None, slice_cache=None):
    """Replay every earlier failed attempt and return its first source and latest decision."""
    contract = Path(contract_path)
    technical_limit = value.get("autonomy", {}).get("technical_retries", 0)
    scope_limit = value.get("autonomy", {}).get("scope_reconciliation_retries", 0)
    workflow.require(type(count) is int and 0 <= count <= technical_limit + scope_limit,
                     "Slice implementation retry budget exceeded")
    root = contract.parent
    operations = root / "operations"
    first = latest = None
    sealed = []
    previous_touched = []
    previous_registered = []
    latest_ref = None
    previous_end = None
    technical_used = scope_used = 0
    for number in range(count):
        phase_id = identifier(base, number)
        start_path = root / "telemetry" / (phase_id + "-start.json")
        end_path = root / "telemetry" / (phase_id + "-end.json")
        task_path = root / "tasks" / (phase_id + ".json")
        path = decision_path(contract, repo, slice_id, phase_id)
        evidence = root / repo / "slices" / slice_id / "author" / phase_id / "evidence"
        for item in (start_path, end_path, task_path, path, evidence, operations):
            workflow.guard_path(item, value)
        start = workflow.guarded_load(start_path, value)
        preintent = load("slice_author_preintent")
        marker, *_ = preintent.paths(contract, phase_id)
        workflow.guard_path(marker, value)
        with agent.operation_journal.open_directory(operations) as directory:
            retired = agent.operation_journal.exists_at(directory, marker.name)
        if retired:
            retired_paths = preintent.validate(contract, value, repo, slice_id, phase_id, workflow=workflow,
                                               journal=agent.operation_journal, agent=agent, live=False)
            decision = workflow.guarded_load(marker, value)
            identity = {"run_id": value["run_id"], "workflow": value["workflow"], "repo": repo,
                        "slice_id": slice_id, "phase_id": phase_id, "phase": "implement"}
            workflow.require(isinstance(start, dict) and all(start.get(key) == item for key, item in identity.items())
                             and start.get("event") == "phase-start" and start.get("slice_author_retry") == latest_ref
                             and workflow.timestamp(start["at"]) <= workflow.timestamp(decision["at"]) <= workflow.timestamp(at)
                             and (previous_end is None or workflow.timestamp(previous_end) <= workflow.timestamp(start["at"])),
                             "Invalid unstarted slice author phase")
            observation = start.get("slice_author_source")
            if start.get("slice_author_git_source") is not None:
                workflow.require(isinstance(observation, dict) and isinstance(observation.get("manifest"), dict),
                                 "Missing scoped Git slice author observation")
                git_author = load("git_initial_slice_author")
                full = git_author.verify(start["slice_author_git_source"], contract, value, repo, slice_id, phase_id,
                                         workflow=workflow)
                git_author.inventory.scope.match_scoped(full, observation["manifest"], workflow.source_names(value, repo),
                                                        workflow=workflow)
            source_paths = binding.verify_historical(contract, value, repo, slice_id, observation, start["at"],
                workflow=workflow, slice_cache=slice_cache, allowed_touched=previous_touched)
            workflow.require(start.get("previous_state_path") == observation["ready_state"]["path"]
                             and start.get("previous_state_sha256") == observation["ready_state"]["sha256"]
                             and decision.get("observation") == observation,
                             "Unstarted slice author does not bind its ready state")
            if latest is not None:
                workflow.require(observation == latest["observation"], "Slice retry source differs from its decision")
            else:
                first = observation
            task = agent.load_task(operations, phase_id, check_live_role=False)
            metadata_path = root / "run.json"
            metadata = workflow.guarded_load(metadata_path, value)
            metadata_sha = workflow.guarded_sha(metadata_path, value)
            started = response.validate_run_metadata(metadata, value, require=workflow.require, timestamp=workflow.timestamp)
            ready = workflow.guarded_load(observation["ready_state"]["path"], value)
            workflow.require(task.get("role") == "implementer" and task.get("session_id") is None
                             and started <= workflow.timestamp(ready["at"])
                             and task.get("prompt", "").startswith(binding.prompt_prefix(value, repo, slice_id,
                                 observation["ready_state"], task_path, observation["schedule_sha256"], metadata_sha)),
                             "Unstarted slice author task does not bind its ready state")
            item = workflow.selected_slice(value, repo, slice_id, value["slice_schedules"][repo]["path"])
            artifact_task = workflow.guarded_load(task_path, value)
            expected_task = {"contract": str(contract), "repo": repo, "repo_path": value["repo_paths"][repo],
                "baseline_dir": str(workflow.guarded_resolve(Path(ready["baseline_dir"]).absolute(), value)),
                "touched": str(root / "tasks" / (base + "-touched.json")), "write_scope": item["write_scope"],
                "evidence_dir": str(evidence), "slice_id": slice_id, "slice_author_phase_id": phase_id}
            workflow.require(artifact_task == expected_task, "Unstarted slice author artifact task differs")
            touched = decision.get("touched")
            workflow.require(isinstance(touched, list) and set(previous_registered) <= set(touched)
                             and decision.get("allowed_touched") == sorted(set(previous_touched) | set(touched))
                             and (final_touched is None or set(touched) <= set(final_touched)),
                             "Unstarted slice author scope differs from its predecessor")
            technical_used += 1
            workflow.require(technical_used <= technical_limit, "Slice retry category budget exceeded")
            previous_touched = allowed_paths(decision)
            previous_registered = touched
            latest = decision
            latest_ref = {"path": str(marker), "sha256": workflow.guarded_sha(marker, value)}
            previous_end = decision["at"]
            sealed.extend((*retired_paths, str(metadata_path), *source_paths))
            continue
        end = workflow.guarded_load(end_path, value)
        decision = workflow.guarded_load(path, value)
        identity = {"run_id": value["run_id"], "workflow": value["workflow"], "repo": repo,
                    "slice_id": slice_id, "phase_id": phase_id, "phase": "implement"}
        workflow.require(isinstance(start, dict) and isinstance(end, dict) and isinstance(decision, dict)
                         and all(start.get(key) == item and end.get(key) == item for key, item in identity.items())
                         and start.get("event") == "phase-start" and end.get("event") == "phase-end"
                         and end.get("status") in {"blocked", "failed", "interrupted"}
                         and end.get("start_sha256") == workflow.guarded_sha(start_path, value)
                         and end.get("slice_author_source") == start.get("slice_author_source")
                         and end.get("slice_author_git_source") == start.get("slice_author_git_source")
                         and end.get("slice_author_retry") == start.get("slice_author_retry")
                         and end.get("previous_state_path") == start.get("previous_state_path")
                         and end.get("previous_state_sha256") == start.get("previous_state_sha256")
                         and start.get("slice_author_retry") == latest_ref,
                         "Invalid prior slice author phase")
        workflow.require(workflow.timestamp(start["at"]) <= workflow.timestamp(end["at"])
                         <= workflow.timestamp(decision.get("at")) <= workflow.timestamp(at)
                         and (previous_end is None or workflow.timestamp(previous_end) <= workflow.timestamp(start["at"])),
                         "Invalid slice retry chronology")
        observation = start.get("slice_author_source")
        if start.get("slice_author_git_source") is not None:
            workflow.require(isinstance(observation, dict) and isinstance(observation.get("manifest"), dict),
                             "Missing scoped Git slice author observation")
            git_author = load("git_initial_slice_author")
            full = git_author.verify(start["slice_author_git_source"], contract, value, repo, slice_id, phase_id,
                                     workflow=workflow)
            git_author.inventory.scope.match_scoped(full, observation["manifest"], workflow.source_names(value, repo),
                                                    workflow=workflow)
        source_paths = binding.verify_historical(contract, value, repo, slice_id, observation, start["at"],
            workflow=workflow, slice_cache=slice_cache, allowed_touched=previous_touched)
        workflow.require(start.get("previous_state_path") == observation["ready_state"]["path"]
                         and start.get("previous_state_sha256") == observation["ready_state"]["sha256"],
                         "Prior slice author does not bind its ready state")
        if latest is not None:
            workflow.require(observation == latest["observation"], "Slice retry source differs from its decision")
        elif first is None:
            first = observation
        operation_paths = workflow.agent_operation_seals(str(contract), value, end)
        workflow.require(bool(operation_paths), "Prior slice author lacks operation evidence")
        task = agent.load_task(operations, phase_id, check_live_role=False)
        declaration, _ = agent.operation_journal.read(operations / (phase_id + "-dispatch.json"))
        agent.validate_dispatch(task, declaration, start)
        metadata_path = root / "run.json"
        workflow.guard_path(metadata_path, value)
        metadata = workflow.guarded_load(metadata_path, value)
        metadata_sha = workflow.guarded_sha(metadata_path, value)
        started = response.validate_run_metadata(metadata, value, require=workflow.require, timestamp=workflow.timestamp)
        ready = workflow.guarded_load(observation["ready_state"]["path"], value)
        workflow.require(task.get("role") == "implementer" and task.get("session_id") is None,
                         "Prior slice author task has the wrong role")
        workflow.require(started <= workflow.timestamp(ready["at"])
                         and task.get("prompt", "").startswith(binding.prompt_prefix(value, repo, slice_id,
                             observation["ready_state"], task_path, observation["schedule_sha256"], metadata_sha)),
                         "Prior slice author task does not bind its ready state")
        item = workflow.selected_slice(value, repo, slice_id, value["slice_schedules"][repo]["path"])
        artifact_task = workflow.guarded_load(task_path, value)
        expected_task = {"contract": str(contract), "repo": repo, "repo_path": value["repo_paths"][repo],
            "baseline_dir": str(workflow.guarded_resolve(Path(ready["baseline_dir"]).absolute(), value)),
            "touched": str(root / "tasks" / (base + "-touched.json")), "write_scope": item["write_scope"],
            "evidence_dir": str(evidence), "slice_id": slice_id, "slice_author_phase_id": phase_id}
        workflow.require(artifact_task == expected_task, "Prior slice author artifact task differs")
        observed = agent.inspect(operations, phase_id, recorded_end=end)
        failure = classifier.failure_for_decision(observed, evidence, decision)
        if (failure is None and end.get("status") == "blocked" and classifier.completed_handoff(observed)
                and decision.get("failure") == "scope-reconciliation"):
            failure = "scope-reconciliation"
        if failure == "scope-reconciliation":
            scope_used += 1
        else:
            technical_used += 1
        workflow.require(technical_used <= technical_limit and scope_used <= scope_limit,
                         "Slice retry category budget exceeded")
        touched = decision.get("touched")
        required_fields = {"schema_version", "phase_id", "at", "end_sha256", "task_sha256", "failure", "touched", "observation"}
        workflow.require(set(decision) in (required_fields, required_fields | {"reconciliation"})
                         and decision.get("schema_version") == 1 and decision.get("phase_id") == phase_id
                         and decision.get("end_sha256") == workflow.guarded_sha(end_path, value)
                         and decision.get("task_sha256") == workflow.guarded_sha(task_path, value)
                         and failure is not None and decision.get("failure") == failure
                         and isinstance(touched, list) and touched == sorted(set(touched))
                         and set(previous_registered) <= set(touched)
                         and (final_touched is None or set(touched) <= set(final_touched)),
                         "Invalid slice retry decision")
        reconciliation = decision.get("reconciliation")
        if reconciliation is not None:
            workflow.require(value.get("telemetry_policy", {}).get("non_git_inventory_required") is True
                             and isinstance(reconciliation, dict)
                             and set(reconciliation) == {"schema_version", "unowned_paths", "source", "inventory"}
                             and reconciliation.get("schema_version") == 1 and isinstance(reconciliation.get("inventory"), dict),
                             "Invalid slice reconciliation")
            ref = reconciliation["inventory"]
            inventory_path = ref.get("path")
            ready_history = workflow.history(root / repo, value)
            workflow.require(ready_history and isinstance(inventory_path, str) and set(ref) == {"path", "sha256"}
                             and ready_history[0][2].get("artifact_hashes", {}).get(inventory_path) == ref.get("sha256")
                             and workflow.guarded_sha(inventory_path, value) == ref.get("sha256"),
                             "Slice reconciliation inventory changed")
            inventory = workflow.guarded_load(inventory_path, value)
            before, after = inventory.get("source"), reconciliation.get("source")
            git_mode = inventory_path == ready_history[0][2].get("slice_source_scope_path")
            expected_head = before.get("head") if git_mode and isinstance(before, dict) else None
            for source in (before, after):
                workflow.require(isinstance(source, dict) and isinstance(source.get("files"), dict)
                                 and source.get("head") == expected_head and source.get("repo_path") == value["repo_paths"][repo]
                                 and source.get("fingerprint") == workflow.state.digest(
                                     {key: source[key] for key in ("repo_path", "head", "files")}),
                                 "Invalid slice reconciliation source")
            names = workflow.state.PathNames(before["repo_path"], workflow.repo_read_excludes(value, repo))
            accepted = set()
            for sibling_id, sibling_ref in observation["accepted_slices"].items():
                sibling = workflow.guarded_load(sibling_ref["path"], value)
                accepted.update(names.keys(sibling["accepted_files"]))
            expected_unowned = sorted(names.changed(before, after, missing=workflow.state.MISSING)
                                      - names.keys(touched) - accepted)
            if git_mode:
                workflow.require(ready_history[0][2].get("git_slice_baselines_path") is not None,
                                 "Git slice reconciliation lacks preserved baselines")
                git_author = load("git_initial_slice_author")
                start_source = git_author.verify(start.get("slice_author_git_source"), contract, value, repo, slice_id,
                                                 phase_id, workflow=workflow)
                initial_files, start_files, after_files = (names.files(item["files"]) for item in (before, start_source, after))
                initial = git_author.inventory.genesis(contract, value, repo, workflow=workflow)
                preserved = names.keys(workflow.guarded_load(initial["baselines"]["path"], value)["paths"])
                prior = names.keys(previous_touched)
                workflow.require(all((key in prior or start_files.get(key, workflow.state.MISSING)
                                      == initial_files.get(key, workflow.state.MISSING))
                                     and (initial_files.get(key, workflow.state.MISSING) == workflow.state.MISSING
                                          or key in preserved)
                                     and (after_files.get(key, {}).get("kind") == "file"
                                          or (after_files.get(key, workflow.state.MISSING) == workflow.state.MISSING
                                              and initial_files.get(key, {}).get("kind") == "file"))
                                     for key in names.keys(expected_unowned)),
                                 "Git slice reconciliation lacks its preserved phase-start state")
            workflow.require(bool(expected_unowned) and reconciliation.get("unowned_paths") == expected_unowned
                             and all(workflow.in_scope(path, item["write_scope"], names) for path in expected_unowned)
                             and (final_touched is None or names.keys(expected_unowned) <= names.keys(final_touched)),
                             "Slice reconciliation does not bind in-scope unregistered changes")
            sealed.append(inventory_path)
        workflow.require(failure != "scope-reconciliation" or reconciliation is not None,
                         "Slice scope reconciliation lacks its observation")
        next_source = decision.get("observation")
        if reconciliation is not None:
            observed_source = next_source.get("manifest") if isinstance(next_source, dict) else None
            workflow.require(isinstance(observed_source, dict) and isinstance(observed_source.get("files"), dict),
                             "Slice reconciliation lacks its scoped source")
            full_files = names.files(reconciliation["source"]["files"])
            scoped_files = names.files(observed_source["files"])
            workflow.require(all(full_files.get(key, workflow.state.MISSING) == content
                                 for key, content in scoped_files.items()), "Slice reconciliation source differs")
        next_paths = binding.verify_historical(contract, value, repo, slice_id, next_source, decision["at"],
            workflow=workflow, slice_cache=slice_cache, allowed_touched=allowed_paths(decision))
        adoption_paths = adoption.validate(contract, value, repo, task_path, evidence, next_source["manifest"], workflow=workflow)
        workflow.require(next_source["ready_state"] == first["ready_state"]
                         and next_source["accepted_slices"] == first["accepted_slices"],
                         "Slice retry changed its ready or accepted sibling states")
        previous_touched = allowed_paths(decision)
        previous_registered = touched
        latest = decision
        latest_ref = {"path": str(path), "sha256": workflow.guarded_sha(path, value)}
        previous_end = end["at"]
        sealed.extend((str(start_path), str(end_path), str(task_path), str(path), str(metadata_path),
                       *operation_paths, *source_paths, *next_paths, *adoption_paths))
    return first, latest, latest_ref, sorted(set(sealed))
