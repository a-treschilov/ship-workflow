"""Audit bounded retries of interrupted slice gate repairs."""

import importlib.util
from pathlib import Path
from datetime import datetime, timezone


def load(name):
    spec = importlib.util.spec_from_file_location("ship_slice_gate_retry_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


agent = load("agent_operation")
common_retry = load("slice_repair_retry")
response = load("agent_slice_gate_result")
binding = load("slice_author_binding")
adoption = load("slice_adoption_proof")


def boundary_path(contract, identifier, value, *, workflow):
    marker, *_ = load("slice_gate_preintent").paths(contract, identifier)
    workflow.guard_path(marker, value)
    with agent.operation_journal.open_directory(marker.parent) as directory:
        retired = agent.operation_journal.exists_at(directory, marker.name)
    return marker if retired else Path(contract).parent / "telemetry" / (identifier + "-end.json")


def checkpoint(value, repo, slice_id, previous_path, previous, identifier, start_path, partial, reference, *, workflow,
               reconciliation=None):
    failure = workflow.guarded_load(reference["path"], value)
    identifiers = [item["id"] for item in failure["failures"]]
    workflow.require(identifiers and identifiers == sorted(set(identifiers)), "Partial gate repair lacks failed checks")
    result = {"schema_version": 1, "kind": "ship-slice-gate-partial-checkpoint-v1", "run_id": value["run_id"],
            "repo": repo, "slice_id": slice_id, "phase_id": identifier, "author_agent_id": previous["author_agent_id"],
            "previous_state_sha256": workflow.guarded_sha(previous_path, value), "start_sha256": workflow.guarded_sha(start_path, value),
            "at": datetime.now(timezone.utc).isoformat(), "source_fingerprint": partial["fingerprint"],
            "failure_sha256": reference["sha256"], "check_ids": identifiers}
    if reconciliation is not None:
        result["reconciliation"] = reconciliation
    return result


def recovery(value, repo, slice_id, identifier, next_id, previous, start_path, end_path, start, end, reference, *, workflow,
             reconciliation=None):
    before, after = start["repair_source"]["manifest"], end["repair_source"]["manifest"]
    names = workflow.state.PathNames(before["repo_path"], workflow.repo_read_excludes(value, repo))
    changed = sorted(names.changed(before, after, missing=workflow.state.MISSING))
    item = workflow.selected_slice(value, repo, slice_id, value["slice_schedules"][repo]["path"])
    workflow.require((changed or reconciliation is not None)
                     and all(workflow.in_scope(path, item["write_scope"], names) for path in changed),
                     "Partial gate repair changes are outside the slice scope")
    result = {"schema_version": 1, "kind": "ship-slice-gate-partial-recovery-v1", "run_id": value["run_id"],
            "repo": repo, "slice_id": slice_id, "phase_id": identifier, "retry_phase_id": next_id,
            "author_agent_id": previous["author_agent_id"], "start_sha256": workflow.guarded_sha(start_path, value),
            "end_sha256": workflow.guarded_sha(end_path, value), "failure_sha256": reference["sha256"],
            "before_fingerprint": before["fingerprint"], "partial_fingerprint": after["fingerprint"],
            "changed_paths": changed, "at": datetime.now(timezone.utc).isoformat()}
    if reconciliation is not None:
        result["reconciliation"] = reconciliation
    return result


def validate_reconciliation(contract, value, repo, slice_id, identifier, task_path, start_path, start, end, ref, *, workflow):
    workflow.require(value.get("telemetry_policy", {}).get("non_git_inventory_required") is True
                     and isinstance(ref, dict) and set(ref) == {"path", "sha256"}, "Invalid slice gate reconciliation reference")
    expected_path = Path(contract).parent / repo / "slices" / slice_id / "gate-repair" / identifier / "reconciliation.json"
    workflow.require(ref["path"] == str(expected_path) and workflow.guarded_sha(expected_path, value) == ref["sha256"],
                     "Slice gate reconciliation changed")
    record = workflow.guarded_load(expected_path, value)
    workflow.require(isinstance(record, dict) and set(record) == {"schema_version", "phase_id", "start_sha256", "task_sha256",
                     "at", "touched", "report"} and record["schema_version"] == 1 and record["phase_id"] == identifier
                     and record["start_sha256"] == workflow.guarded_sha(start_path, value)
                     and record["task_sha256"] == workflow.guarded_sha(task_path, value)
                     and workflow.timestamp(start["at"]) <= workflow.timestamp(record["at"]) <= workflow.timestamp(end["at"]),
                     "Invalid slice gate reconciliation")
    touched, report = record["touched"], record["report"]
    workflow.require(isinstance(touched, list) and touched == sorted(set(touched))
                     and isinstance(report, dict) and set(report) == {"schema_version", "unowned_paths", "source", "inventory"}
                     and report["schema_version"] == 1 and isinstance(report["inventory"], dict),
                     "Invalid slice gate reconciliation report")
    inventory_ref = report["inventory"]
    events = workflow.history(Path(contract).parent / repo, value)
    inventory_path = inventory_ref.get("path")
    workflow.require(events and set(inventory_ref) == {"path", "sha256"} and isinstance(inventory_path, str)
                     and events[0][2].get("artifact_hashes", {}).get(inventory_path) == inventory_ref["sha256"]
                     and events[0][2].get("non_git_inventory_path") == inventory_path
                     and events[0][2].get("non_git_inventory_sha256") == inventory_ref["sha256"]
                     and workflow.guarded_sha(inventory_path, value) == inventory_ref["sha256"],
                     "Slice gate reconciliation inventory changed")
    inventory = workflow.guarded_load(inventory_path, value)
    workflow.require(isinstance(inventory, dict) and inventory.get("run_id") == value["run_id"]
                     and inventory.get("repo") == repo and inventory.get("contract_sha256") == workflow.guarded_sha(contract, value),
                     "Slice gate reconciliation inventory belongs to another run")
    initial, source = inventory.get("source"), report["source"]
    expected_root = str(workflow.guarded_resolve(Path(value["repo_paths"][repo]).absolute(), value))
    for manifest in (initial, source):
        workflow.require(isinstance(manifest, dict) and isinstance(manifest.get("files"), dict)
                         and manifest.get("head") is None and manifest.get("repo_path") == expected_root
                         and manifest.get("fingerprint") == workflow.state.digest(
                             {key: manifest[key] for key in ("repo_path", "head", "files")}),
                         "Invalid slice gate reconciliation source")
    names = workflow.state.PathNames(initial["repo_path"], workflow.repo_read_excludes(value, repo))
    previous = workflow.guarded_load(start["previous_state_path"], value)
    task = workflow.guarded_load(task_path, value)
    tracked = workflow.scope_input(task["touched"], value)
    item = workflow.selected_slice(value, repo, slice_id, value["slice_schedules"][repo]["path"])
    workflow.require(names.keys(previous["touched"]) <= names.keys(touched) <= names.keys(tracked)
                     and all(workflow.in_scope(path, item["write_scope"], names) for path in touched),
                     "Slice gate reconciliation touched scope differs")
    accepted = set()
    observation = start["slice_repair_source"]
    for sibling_ref in observation["accepted_slices"].values():
        accepted.update(names.keys(workflow.guarded_load(sibling_ref["path"], value)["accepted_files"]))
    unowned = sorted(names.changed(initial, source, missing=workflow.state.MISSING) - names.keys(touched) - accepted)
    workflow.require(unowned and report["unowned_paths"] == unowned
                     and all(workflow.in_scope(path, item["write_scope"], names) for path in unowned),
                     "Slice gate reconciliation does not bind in-scope unregistered changes")
    scoped = end["repair_source"]["manifest"]
    full_files, scoped_files = names.files(source["files"]), names.files(scoped["files"])
    workflow.require(all(full_files.get(key, workflow.state.MISSING) == content for key, content in scoped_files.items()),
                     "Slice gate reconciliation differs from its phase end")
    return record, inventory_path


def failure_category(observed, operations, identifier, evidence, reconciliation):
    failure = common_retry.observed_failure(observed, operations, identifier, agent_operation=agent)
    if failure is not None:
        return "technical", failure
    author = observed.get("agent") if isinstance(observed, dict) else None
    if reconciliation is not None and isinstance(author, dict) and author.get("status") == "completed":
        try:
            handoff = response.decode(author.get("result"))
            if handoff.get("status") == "done":
                response.handoff_paths(handoff, evidence)
                return "scope-reconciliation", "scope-reconciliation"
        except (ValueError, KeyError, TypeError):
            pass
    return None, None


def validate_chain(contract_path, value, repo, slice_id, previous_path, previous, reservation_path, count, at, *, workflow):
    contract, root = Path(contract_path), Path(contract_path).parent
    operations = root / "operations"
    reservation = workflow.guarded_load(reservation_path, value)
    reservation_sha = workflow.guarded_sha(reservation_path, value)
    reference = reservation.get("slice_gate_reservation")
    workflow.require(isinstance(reference, dict) and reference.get("slice_id") == slice_id
                     and reference.get("slice_state_path") == str(previous_path)
                     and reference.get("slice_state_sha256") == workflow.guarded_sha(previous_path, value),
                     "Slice gate retry reservation differs")
    technical_limit = value["autonomy"]["technical_retries"]
    scope_limit = value["autonomy"].get("scope_reconciliation_retries", 0)
    workflow.require(type(count) is int and 0 <= count <= technical_limit + scope_limit,
                     "Slice gate repair technical retry budget exceeded")
    base = "auto-slice-gate-fix-" + reservation_sha
    sealed, prior, last_end = [], {}, workflow.timestamp(reservation["at"])
    last_source, expected_recovery = None, None
    allowed = set(previous.get("touched", []))
    pending_adoptions, latest_report = set(), None
    technical_used = scope_used = 0
    for number in range(count):
        identifier = base if number == 0 else base + "-retry-" + str(number)
        task_path = root / "tasks" / (identifier + ".json")
        start_path, end_path = (root / "telemetry" / (identifier + suffix) for suffix in ("-start.json", "-end.json"))
        for path in (operations, task_path, start_path, end_path):
            workflow.guard_path(path, value)
        start = workflow.guarded_load(start_path, value)
        preintent = load("slice_gate_preintent")
        marker, *_ = preintent.paths(contract, identifier)
        workflow.guard_path(marker, value)
        with agent.operation_journal.open_directory(operations) as directory:
            retired = agent.operation_journal.exists_at(directory, marker.name)
        if retired:
            retired_paths = preintent.validate(contract, value, repo, slice_id, identifier, previous_path, reservation_path,
                workflow=workflow, journal=agent.operation_journal, agent=agent, live=False)
            decision = workflow.guarded_load(marker, value)
            identity = {"run_id": value["run_id"], "workflow": value["workflow"], "repo": repo, "slice_id": slice_id,
                        "phase_id": identifier, "phase": "gate-fix", "action": "gate-fix",
                        "previous_state_path": str(previous_path), "previous_state_sha256": workflow.guarded_sha(previous_path, value),
                        "gate_reservation_state_path": str(reservation_path), "gate_reservation_state_sha256": reservation_sha,
                        "agent_id": previous["author_agent_id"]}
            workflow.require(isinstance(start, dict) and all(start.get(key) == item for key, item in identity.items())
                and start.get("event") == "phase-start" and last_end <= workflow.timestamp(start["at"]) <= workflow.timestamp(at),
                "Invalid unstarted slice gate repair attempt")
            boundaries = start.get("prior_repair_boundaries", {})
            workflow.require(isinstance(boundaries, dict) and all(boundaries.get(path) == digest for path, digest in prior.items()),
                             "Unstarted slice gate repair omits prior boundaries")
            source, observation = start.get("repair_source", {}).get("manifest"), start.get("slice_repair_source")
            workflow.require(isinstance(source, dict) and decision.get("source") == source
                and isinstance(observation, dict) and decision.get("slice_source") == observation
                and start.get("repair_recovery_path") == expected_recovery,
                "Unstarted slice gate repair source or recovery differs")
            if last_source is not None:
                workflow.require(workflow.state.same_source(last_source, source, workflow.repo_read_excludes(value, repo)),
                                 "Unstarted slice gate repair differs from previous source")
            if expected_recovery is not None:
                workflow.require(start.get("repair_recovery_sha256") == workflow.guarded_sha(expected_recovery, value),
                                 "Unstarted slice gate repair recovery changed")
            sealed.extend(binding.verify_historical(contract, value, repo, slice_id, observation, start["at"],
                                                    workflow=workflow, partial_source=last_source, allowed_touched=sorted(allowed)))
            reference_source = observation["manifest"]
            names = workflow.state.PathNames(reference_source["repo_path"], workflow.repo_read_excludes(value, repo))
            expected_files, actual_files = names.files(reference_source["files"]), names.files(source["files"])
            workflow.require(source["repo_path"] == reference_source["repo_path"] and source["head"] == reference_source["head"]
                and all(expected_files.get(key, workflow.state.MISSING) == content for key, content in actual_files.items()),
                "Unstarted slice gate repair start source differs")
            task = agent.load_task(operations, identifier, check_live_role=False)
            workflow.require(task.get("role") == "implementer" and task.get("session_id") == previous["author_agent_id"]
                and task.get("prompt", "").startswith(response.bound_prompt(value, repo, slice_id, previous_path,
                    previous, task_path, value["slice_schedules"][repo]["sha256"], reference)),
                "Unstarted slice gate repair dispatch differs")
            if number:
                prior_id = base if number == 1 else base + "-retry-" + str(number - 1)
                prior_boundary = boundary_path(contract, prior_id, value, workflow=workflow)
                retry_marker = common_retry.retry.reference_marker({"path": str(prior_boundary),
                    "sha256": workflow.guarded_sha(prior_boundary, value)})
                workflow.require(task["prompt"].splitlines().count(retry_marker) == 1,
                                 "Unstarted slice gate repair lacks its previous attempt")
            if pending_adoptions:
                workflow.require(expected_recovery is not None and latest_report is not None,
                                 "Unstarted slice gate repair lacks reconciliation")
                reconciliation_ref = workflow.guarded_load(expected_recovery, value)["reconciliation"]
                workflow.require(task["prompt"].splitlines().count(response.reconciliation_marker(
                    reconciliation_ref, pending_adoptions)) == 1, "Unstarted slice gate reconciliation differs")
            slice_events = workflow.history(root / repo / "slices" / slice_id, value)
            original_path = slice_events[0][2]["implementation_task_path"]
            original = workflow.guarded_load(original_path, value)
            original_phase = slice_events[0][2]["implementation_phase_id"]
            original_operation_path = operations / (original_phase + "-task.json")
            original_operation = agent.load_task(operations, original_phase, check_live_role=False)
            workflow.require(original_operation.get("role") == "implementer" and original_operation.get("host") == task.get("host")
                and original_operation.get("role_sha256") == task.get("role_sha256"),
                "Unstarted slice gate repair role differs from its original author")
            expected = {**original, "slice_author_phase_id": identifier,
                        "evidence_dir": str(root / repo / "slices" / slice_id / "gate-repair" / identifier / "evidence")}
            workflow.require(workflow.guarded_load(task_path, value) == expected, "Unstarted slice gate task differs")
            technical_used += 1
            workflow.require(technical_used <= technical_limit, "Slice gate repair technical retry budget exceeded")
            prior[str(start_path)] = workflow.guarded_sha(start_path, value)
            last_end, last_source = workflow.timestamp(start["at"]), source
            sealed.extend((*retired_paths, str(original_operation_path), str(original_path)))
            continue
        end = workflow.guarded_load(end_path, value)
        identity = {"run_id": value["run_id"], "workflow": value["workflow"], "repo": repo, "slice_id": slice_id,
                    "phase_id": identifier, "phase": "gate-fix", "action": "gate-fix",
                    "previous_state_path": str(previous_path), "previous_state_sha256": workflow.guarded_sha(previous_path, value),
                    "gate_reservation_state_path": str(reservation_path), "gate_reservation_state_sha256": reservation_sha,
                    "agent_id": previous["author_agent_id"]}
        workflow.require(isinstance(start, dict) and isinstance(end, dict)
                         and all(start.get(key) == item and (end.get(key) == item or key == "agent_id" and end.get(key) is None)
                                 for key, item in identity.items())
                         and start.get("event") == "phase-start" and end.get("event") == "phase-end"
                         and end.get("status") in {"blocked", "failed", "interrupted"}
                         and end.get("start_sha256") == workflow.guarded_sha(start_path, value)
                         and last_end <= workflow.timestamp(start["at"]) <= workflow.timestamp(end["at"]) <= workflow.timestamp(at),
                         "Invalid prior slice gate repair attempt")
        boundaries = start.get("prior_repair_boundaries", {})
        workflow.require(isinstance(boundaries, dict) and all(boundaries.get(path) == digest for path, digest in prior.items()),
                         "Slice gate retry omits prior boundaries")
        observation = start.get("slice_repair_source")
        workflow.require(isinstance(observation, dict) and observation == end.get("slice_repair_source"),
                         "Prior slice gate repair source differs")
        workflow.require(start.get("repair_recovery_path") == expected_recovery, "Slice gate retry recovery differs")
        if expected_recovery is not None:
            workflow.require(start.get("repair_recovery_sha256") == workflow.guarded_sha(expected_recovery, value),
                             "Slice gate retry recovery changed")
        sealed.extend(binding.verify_historical(contract, value, repo, slice_id, observation, start["at"], workflow=workflow,
                                                partial_source=last_source, allowed_touched=sorted(allowed)))
        before, after = start.get("repair_source", {}).get("manifest"), end.get("repair_source", {}).get("manifest")
        workflow.require(isinstance(before, dict) and isinstance(after, dict), "Missing slice gate repair source")
        for boundary, source in ((start, before), (end, after)):
            workflow.require(set(source) == {"repo_path", "head", "files", "fingerprint"}
                             and isinstance(source.get("files"), dict)
                             and source.get("fingerprint") == workflow.state.digest(
                                 {key: source[key] for key in ("repo_path", "head", "files")})
                             and boundary.get("repair_source", {}).get("contract_sha256") == workflow.guarded_sha(contract, value),
                             "Invalid prior slice gate repair source")
        if last_source is not None:
            workflow.require(workflow.state.same_source(last_source, before, workflow.repo_read_excludes(value, repo)),
                             "Slice gate retry did not resume its prior source")
        reference_source = observation["manifest"]
        names = workflow.state.PathNames(reference_source["repo_path"], workflow.repo_read_excludes(value, repo))
        source_files, before_files = names.files(reference_source["files"]), names.files(before["files"])
        workflow.require(before["repo_path"] == reference_source["repo_path"] and before["head"] == reference_source["head"]
                         and all(source_files.get(key, workflow.state.MISSING) == content for key, content in before_files.items()),
                         "Prior slice gate repair start source differs")
        operation_paths = workflow.agent_operation_seals(str(contract), value, end)
        workflow.require(bool(operation_paths), "Prior slice gate repair operation evidence is missing")
        raw = workflow.guarded_load(operations / (identifier + "-task.json"), value)
        workflow.require(isinstance(raw, dict) and isinstance(raw.get("locks"), list), "Invalid slice gate retry operation")
        for path in [Path("/tmp"), value["repo_paths"][repo], raw.get("cwd"), raw.get("role_snapshot_path"),
                     raw.get("phase_start_path"), *(entry.get("path") for entry in raw["locks"] if isinstance(entry, dict)),
                     *(operations / (identifier + suffix) for suffix in (".lock", "-dispatch.json", "-task.json", "-role.json",
                        "-intent.json", "-result.json", "-process.json", "-process-end.json", "-stdout", "-stderr"))]:
            workflow.require(isinstance(path, (str, Path)) and Path(path).is_absolute(), "Invalid slice gate retry path")
            workflow.guard_path(path, value)
        workflow.require(all(isinstance(entry, dict) and isinstance(entry.get("path"), str) for entry in raw["locks"]),
                         "Invalid slice gate retry locks")
        task = agent.load_task(operations, identifier, check_live_role=False)
        declaration, _ = agent.operation_journal.read(operations / (identifier + "-dispatch.json"))
        agent.validate_dispatch(task, declaration, start)
        workflow.require(task.get("role") == "implementer" and task.get("session_id") == previous["author_agent_id"]
                         and task.get("prompt", "").startswith(response.bound_prompt(value, repo, slice_id, previous_path,
                             previous, task_path, value["slice_schedules"][repo]["sha256"], reference)),
                         "Prior slice gate repair dispatch differs")
        if number:
            prior_id = base if number == 1 else base + "-retry-" + str(number - 1)
            prior_end = boundary_path(contract, prior_id, value, workflow=workflow)
            marker = common_retry.retry.reference_marker({"path": str(prior_end), "sha256": workflow.guarded_sha(prior_end, value)})
            workflow.require(task["prompt"].splitlines().count(marker) == 1, "Slice gate retry lacks its source attempt")
        if pending_adoptions:
            workflow.require(expected_recovery is not None and latest_report is not None,
                             "Prior slice gate retry lacks its reconciliation")
            reconciliation_ref = workflow.guarded_load(expected_recovery, value)["reconciliation"]
            workflow.require(task["prompt"].splitlines().count(response.reconciliation_marker(reconciliation_ref, pending_adoptions)) == 1,
                             "Prior slice gate retry dispatch differs from reconciliation")
        observed = agent.inspect(operations, identifier, recorded_end=end)
        original_path = workflow.history(root / repo / "slices" / slice_id, value)[0][2]["implementation_task_path"]
        original = workflow.guarded_load(original_path, value)
        expected = {**original, "slice_author_phase_id": identifier,
                    "evidence_dir": str(root / repo / "slices" / slice_id / "gate-repair" / identifier / "evidence")}
        workflow.require(workflow.guarded_load(task_path, value) == expected, "Prior slice gate repair task differs")
        changed = not workflow.state.same_source(before, after, workflow.repo_read_excludes(value, repo))
        expected_recovery = None
        checkpoint_path = root / repo / "slices" / slice_id / "gate-repair" / identifier / "partial-checkpoint.json"
        checkpoint_data = workflow.guarded_load(checkpoint_path, value) if end.get("checkpoint_path") == str(checkpoint_path) else None
        reconciliation = checkpoint_data.get("reconciliation") if isinstance(checkpoint_data, dict) else None
        category, _ = failure_category(observed, operations, identifier, Path(expected["evidence_dir"]), reconciliation)
        workflow.require(category is not None, "Prior slice gate repair is not retryable")
        if category == "technical":
            technical_used += 1
        else:
            scope_used += 1
        workflow.require(technical_used <= technical_limit and scope_used <= scope_limit,
                         "Slice gate retry category budget exceeded")
        report, inventory_path = (None, None)
        if reconciliation is not None:
            report, inventory_path = validate_reconciliation(contract, value, repo, slice_id, identifier, task_path,
                                                               start_path, start, end, reconciliation, workflow=workflow)
            pending_adoptions.update(report["report"]["unowned_paths"])
            sealed.extend([reconciliation["path"], inventory_path])
        adopted_paths = adoption.validate(contract, value, repo, task_path, Path(expected["evidence_dir"]), after, workflow=workflow)
        for path in adopted_paths:
            if Path(path).parent.name == "adoptions":
                pending_adoptions.discard(names.key(workflow.guarded_load(path, value)["path"]))
        sealed.extend(adopted_paths)
        if changed or reconciliation is not None:
            workflow.require(end.get("agent_id") == previous["author_agent_id"], "Partial gate repair author was not observed")
            repair_dir = root / repo / "slices" / slice_id / "gate-repair" / identifier
            expected_checkpoint = checkpoint(value, repo, slice_id, previous_path, previous, identifier, start_path, after,
                                             reference, workflow=workflow, reconciliation=reconciliation)
            workflow.require(isinstance(checkpoint_data, dict), "Missing partial gate repair checkpoint")
            expected_checkpoint["at"] = checkpoint_data.get("at")
            workflow.require(checkpoint_data == expected_checkpoint and end.get("checkpoint_path") == str(checkpoint_path)
                             and end.get("checkpoint_sha256") == workflow.guarded_sha(checkpoint_path, value)
                             and workflow.timestamp(start["at"]) <= workflow.timestamp(checkpoint_data["at"])
                             <= workflow.timestamp(end["at"]), "Invalid partial gate repair checkpoint")
            recovery_path = repair_dir / "recovery.json"
            saved = workflow.guarded_load(recovery_path, value)
            expected_data = recovery(value, repo, slice_id, identifier, base + "-retry-" + str(number + 1), previous,
                                     start_path, end_path, start, end, reference, workflow=workflow, reconciliation=reconciliation)
            workflow.require(isinstance(saved, dict), "Missing partial gate repair recovery")
            expected_data["at"] = saved.get("at")
            workflow.require(saved == expected_data and workflow.timestamp(end["at"]) <= workflow.timestamp(saved["at"])
                             <= workflow.timestamp(at), "Invalid partial gate repair recovery")
            tracked = workflow.scope_input(expected["touched"], value)
            unregistered = set(report["report"]["unowned_paths"]) if report is not None else set()
            workflow.require(names.keys(saved["changed_paths"]) <= names.keys(tracked) | names.keys(unregistered),
                             "Partial gate repair contains unregistered paths")
            allowed.update(saved["changed_paths"])
            allowed.update(unregistered)
            sealed.extend([str(checkpoint_path), str(recovery_path)])
            expected_recovery = str(recovery_path)
            latest_report = report
        else:
            latest_report = None
        last_source = after
        for path in (start_path, end_path):
            prior[str(path)] = workflow.guarded_sha(path, value)
        sealed.extend([str(start_path), str(end_path), str(task_path), str(original_path), *operation_paths])
        last_end = workflow.timestamp(end["at"])
    return sorted(set(sealed)), prior, last_source, expected_recovery, sorted(allowed), sorted(pending_adoptions), latest_report
