"""Bind independent slicer observations into a prepared autonomous candidate."""

import copy
import hashlib
import importlib.util
import json
from pathlib import Path


def load(name):
    spec = importlib.util.spec_from_file_location("ship_slicer_candidate_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


slicer = load("autonomous_slicer")
selection = load("autonomous_slicer_selection")
state, journal = slicer.state, slicer.journal


def encoded(value):
    return (json.dumps(value, sort_keys=True, ensure_ascii=True) + "\n").encode()


def assemble(project_root, run_dir, context, candidate, results):
    """Produce contract and schedule bytes, with no lifecycle publication."""
    project, run = Path(project_root), Path(run_dir)
    if not project.is_absolute() or not run.is_absolute() or ".." in project.parts or ".." in run.parts:
        raise ValueError("Slicer candidate requires absolute canonical paths")
    if not isinstance(candidate, dict) or not isinstance(candidate.get("contract"), dict):
        raise ValueError("Invalid autonomous candidate")
    base = candidate["contract"]
    base_bytes = encoded(base)
    base_hash = hashlib.sha256(base_bytes).hexdigest()
    repos = base.get("repos")
    descriptors, binding = candidate.get("scope_descriptors"), candidate.get("bootstrap_binding")
    expected_binding = {"schema_version": 1, "project_root": str(project), "run_dir": str(run),
                        "workflow": base.get("workflow"), "description": context.get("original_request"),
                        "plan_path": base.get("plan_path") if base.get("workflow") == "ship" else None,
                        "source_sha256": context.get("source_sha256"), "contract_sha256": base_hash,
                        "scope_descriptors": descriptors}
    if (candidate.get("contract_bytes") != base_bytes or candidate.get("contract_sha256") != base_hash
            or not isinstance(repos, list) or not repos or not isinstance(descriptors, dict)
            or set(descriptors) != set(repos) or not isinstance(binding, dict)
            or candidate.get("bootstrap_sha256") != state.digest(binding)
            or binding.get("contract_sha256") != base_hash or binding.get("scope_descriptors") != descriptors
            or binding != expected_binding or candidate.get("source_sha256") != context.get("source_sha256")
            or candidate.get("description") != context.get("original_request")
            or base.get("run_id") != run.name or not isinstance(results, dict) or set(results) != set(repos)
            or base.get("slice_schedules") or base.get("autonomous_slicer_bindings")):
        raise ValueError("Slicer candidate differs from the original bootstrap")
    for repo in repos:
        descriptor = descriptors[repo]
        if (not isinstance(descriptor, dict) or set(descriptor) != {"schema_version", "run_id", "repo", "contract_sha256",
                                                                          "scope", "source_scope", "excludes"}
                or descriptor.get("schema_version") != 1 or descriptor.get("run_id") != run.name
                or descriptor.get("repo") != repo or descriptor.get("contract_sha256") != base_hash):
            raise ValueError("Slicer candidate scope binding differs")
    policies = state.read_policy_input(base)
    contract, decisions, schedules = copy.deepcopy(base), {}, {}
    for repo in repos:
        result = results[repo]
        if not isinstance(result, dict) or result.get("status") != "proposed":
            raise ValueError("Slicer result is not a completed proposal")
        operation_dir, phase_id = result.get("operation_dir"), result.get("phase_id")
        if not isinstance(operation_dir, str) or not isinstance(phase_id, str):
            raise ValueError("Slicer result lacks an operation binding")
        revision, feedback = result.get("revision", 0), result.get("feedback")
        audit = slicer.audit(project, context, base, repo, operation_dir, phase_id, revision=revision, feedback=feedback)
        if (audit.get("proposal") != result.get("proposal") or audit.get("session_id") != result.get("session_id")
                or audit.get("finished_at") != result.get("finished_at")):
            raise ValueError("Slicer result differs from the observed operation")
        selected = selection.select(base, repo, audit["proposal"], authorization=base["autonomy"]["user_authorization"],
                                    operation_end_at=audit["finished_at"], approved_at=audit["finished_at"])
        hashes = {}
        for item in audit["sealed_paths"]:
            path = state.guard_excluded_paths(Path(item), policies, pinned=bool(policies))
            hashes[str(path)] = journal.file_sha256(path)
        decision = {"operation_dir": operation_dir, "phase_id": phase_id, "session_id": audit["session_id"],
                    "finished_at": audit["finished_at"], "revision": revision, "feedback": feedback,
                    "decision": selected["decision"], "artifact_hashes": hashes}
        if selected["schedule"] is not None:
            path = run / "inputs" / ("autonomous-slices-" + state.digest(repo) + ".json")
            state.guard_excluded_paths(path, policies, pinned=bool(policies))
            content = encoded(selected["schedule"])
            digest = hashlib.sha256(content).hexdigest()
            schedules[repo] = {"path": str(path), "sha256": digest, "content": content}
            decision["schedule_sha256"] = digest
        decisions[repo] = decision
    contract["autonomous_slicer_bindings"] = decisions
    if schedules:
        contract["slice_schedules"] = {repo: {"path": item["path"], "sha256": item["sha256"]}
                                       for repo, item in schedules.items()}
        contract.setdefault("telemetry_policy", {})["agent_slice_implementation_required"] = True
    payload, new_descriptors = encoded(contract), copy.deepcopy(descriptors)
    contract_hash = hashlib.sha256(payload).hexdigest()
    for repo in repos:
        new_descriptors[repo]["contract_sha256"] = contract_hash
    new_binding = {**copy.deepcopy(binding), "contract_sha256": contract_hash, "scope_descriptors": new_descriptors}
    return {**candidate, "contract": contract, "contract_bytes": payload, "contract_sha256": contract_hash,
            "scope_descriptors": new_descriptors, "bootstrap_binding": new_binding,
            "bootstrap_sha256": state.digest(new_binding), "slicer_schedules": schedules}


def validate(contract_path, value, *, guard_path, guarded_resolve, guarded_load, guarded_sha, guarded_exists, require, draft=False):
    """Replay the independent slicers and verify the exact selected contract."""
    decisions = value.get("autonomous_slicer_bindings")
    if decisions is None:
        return []
    path = guarded_resolve(Path(contract_path).absolute(), value)
    run = path.parent
    require(path.is_absolute() and path.name == "contract.json" and len(path.parents) >= 4,
            "Invalid autonomous slicer contract path")
    project = path.parents[3]
    require(run.parent == project / "plans" / ("." + value["workflow"] + "-runs")
            and run.name == value["run_id"] and isinstance(decisions, dict)
            and set(decisions) == set(value["repos"]), "Autonomous slicer decisions do not cover the contract")
    base, context, schedules, sealed = None, None, {}, []
    for repo in value["repos"]:
        decision = decisions[repo]
        required = {"operation_dir", "phase_id", "session_id", "finished_at", "revision", "feedback", "decision", "artifact_hashes"}
        require(isinstance(decision, dict) and decision.get("decision") in {"sliced", "unsliced"}
                and set(decision) == required | ({"schedule_sha256"} if decision["decision"] == "sliced" else set())
                and isinstance(decision.get("artifact_hashes"), dict), "Invalid autonomous slicer decision")
        directory = Path(decision.get("operation_dir", ""))
        require(directory.is_absolute() and directory.parent == project / "plans/.proposal-operations",
                "Slicer operation is outside the authorized preparation directory")
        guard_path(directory, value, scope=True)
        for item, digest in decision["artifact_hashes"].items():
            require(isinstance(item, str) and Path(item).is_absolute() and isinstance(digest, str),
                    "Invalid slicer evidence hash")
            guard_path(item, value)
            require(guarded_sha(item, value) == digest, "Slicer operation evidence changed")
        recorded_context = guarded_load(directory / "context.json", value)
        recorded_draft = guarded_load(directory / "contract-draft.json", value)
        require(isinstance(recorded_context, dict) and isinstance(recorded_draft, dict)
                and recorded_draft.get("slicer_draft") is True, "Invalid slicer operation inputs")
        recorded_base = {key: item for key, item in recorded_draft.items() if key != "slicer_draft"}
        if base is None:
            base, context = recorded_base, recorded_context
        require(recorded_base == base and recorded_context == context, "Slicer operations used different inputs")
        audit = slicer.audit(project, context, base, repo, directory, decision["phase_id"],
                             revision=decision["revision"], feedback=decision["feedback"])
        expected_hashes = {item: guarded_sha(item, value) for item in audit["sealed_paths"]}
        require(decision["artifact_hashes"] == expected_hashes and audit["session_id"] == decision["session_id"]
                and audit["finished_at"] == decision["finished_at"], "Slicer decision differs from its operation")
        selected = selection.select(base, repo, audit["proposal"], authorization=base["autonomy"]["user_authorization"],
                                    operation_end_at=audit["finished_at"], approved_at=audit["finished_at"])
        require(selected["decision"] == decision["decision"], "Slicer decision differs from its recommendation")
        if selected["schedule"] is not None:
            schedule_path = run / "inputs" / ("autonomous-slices-" + state.digest(repo) + ".json")
            content = encoded(selected["schedule"])
            digest = hashlib.sha256(content).hexdigest()
            require(decision["schedule_sha256"] == digest, "Slicer schedule differs from the observed proposal")
            guard_path(schedule_path, value)
            if not draft or guarded_exists(schedule_path, value):
                require(guarded_sha(schedule_path, value) == digest, "Slicer schedule changed")
                sealed.append(str(schedule_path))
            schedules[repo] = {"path": str(schedule_path), "sha256": digest}
        sealed.extend(audit["sealed_paths"])
    require(isinstance(base, dict) and base.get("run_id") == value["run_id"]
            and context.get("workflow") == value["workflow"] and context.get("repositories") == [
                {"id": repo, "path": value["repo_paths"][repo]} for repo in value["repos"]],
            "Slicer inputs differ from the run")
    if value["workflow"] == "ship":
        require(context.get("source_sha256") == value.get("plan_sha256")
                and context.get("source_path") == value.get("plan_path"), "Slicer does not bind the approved plan")
    expected = copy.deepcopy(base)
    expected["autonomous_slicer_bindings"] = decisions
    if schedules:
        expected["slice_schedules"] = schedules
        expected.setdefault("telemetry_policy", {})["agent_slice_implementation_required"] = True
    actual = {key: item for key, item in value.items() if not key.startswith("_")}
    require(actual == expected, "Contract differs from the independently sliced candidate")
    return sorted(set(sealed))


def resolve(project_root, run_dir, context, candidate, host, executable, *, technical_limit=3, deadline=None,
            revision=0, feedback=None):
    """Start or rejoin each slicer, then validate every candidate schedule."""
    base = candidate["contract"]
    results = {}
    for repo in base["repos"]:
        result = slicer.advance(project_root, context, base, repo, host, executable,
            authorization=base["autonomy"]["user_authorization"], approved_at=base["autonomy"]["approved_at"],
            technical_limit=technical_limit, deadline=deadline, revision=revision, feedback=feedback)
        if result.get("status") != "proposed":
            return {**result, "stage": "slicer", "repo": repo}
        results[repo] = result
    assembled = assemble(project_root, run_dir, context, candidate, results)
    if assembled["slicer_schedules"] and len(base["repos"]) > 1 and not base.get("independent_repos"):
        raise ValueError("Sliced cross-repository handoffs are not yet supported; preserve the handoff and use whole-repo execution")
    workflow = slicer.planner_module().context_module.prepare.existing.workflow
    temporary = copy.deepcopy(assembled["contract"])
    temporary["_contract_path"] = str(Path(run_dir) / "contract.json")
    for repo, item in assembled["slicer_schedules"].items():
        validation_path = Path(results[repo]["operation_dir"]) / "validated-schedule.json"
        policies = state.read_policy_input(assembled["contract"])
        state.guard_excluded_paths(validation_path, policies, pinned=bool(policies))
        try:
            journal.publish(validation_path, json.loads(item["content"]))
        except FileExistsError:
            if journal.read(validation_path)[0] != json.loads(item["content"]):
                raise ValueError("Existing slicer validation schedule differs")
        if journal.file_sha256(validation_path) != item["sha256"]:
            raise ValueError("Slicer validation schedule bytes differ")
        temporary["slice_schedules"][repo] = {"path": str(validation_path), "sha256": item["sha256"]}
    try:
        for repo, item in temporary.get("slice_schedules", {}).items():
            _, plan = workflow.checked_slice_schedule(temporary, repo, item["path"])
            if any(len(group) != 1 for group in plan["groups"]):
                raise ValueError("Slicer candidate did not produce sequential execution groups")
    except (TypeError, KeyError, IndexError) as error:
        raise ValueError("Invalid slicer schedule structure: " + str(error)) from error
    return {"status": "ready", "candidate": assembled}
