"""Load and validate workflow contracts and their recorded amendments."""

import copy
from functools import lru_cache
import hashlib
import importlib.util
import json
from pathlib import Path
from typing import Any, NamedTuple


@lru_cache(maxsize=1)
def scenario_observation():
    spec = importlib.util.spec_from_file_location("ship_contract_scenario_observation",
                                                   Path(__file__).with_name("scenario_observation.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ContractAccess(NamedTuple):
    GateFixLineage: Any
    VERSION: Any
    absolute_file: Any
    budget_continuity: Any
    check_command: Any
    check_related_budgets: Any
    checked_slice_schedule: Any
    continuity_declarations: Any
    continuity_history_seals: Any
    contract_rules: Any
    delivery_scope: Any
    fix_amendment_records: Any
    guard_path: Any
    guarded_exists: Any
    guarded_sha: Any
    history: Any
    legacy_repair_evidence: Any
    read_policy: Any
    repo_handoffs: Any
    replacement_chain: Any
    require: Any
    require_local_mode: Any
    requirement_amendment: Any
    sha: Any
    slicer: Any
    state: Any
    store: Any
    store_file: Any
    successor_review_base: Any
    unique_ids: Any
    validate_store_declarations: Any
    validate_autonomous_slicer: Any
    verify_archived_plan: Any
    with_read_policy: Any


def contract(path, *, draft=None, pending_replacement=None, inherited_policy=(), excluded_related_runs=(), related_inputs=None, lineage_cache=None, slicer_draft=False, bootstrap_source=None, expected_sha256=None, access):
    GateFixLineage = access.GateFixLineage
    VERSION = access.VERSION
    absolute_file = access.absolute_file
    budget_continuity = access.budget_continuity
    check_command = access.check_command
    check_related_budgets = access.check_related_budgets
    checked_slice_schedule = access.checked_slice_schedule
    continuity_declarations = access.continuity_declarations
    continuity_history_seals = access.continuity_history_seals
    contract_rules = access.contract_rules
    delivery_scope = access.delivery_scope
    fix_amendment_records = access.fix_amendment_records
    guard_path = access.guard_path
    guarded_exists = access.guarded_exists
    guarded_sha = access.guarded_sha
    history = access.history
    legacy_repair_evidence = access.legacy_repair_evidence
    read_policy = access.read_policy
    replacement_chain = access.replacement_chain
    require = access.require
    require_local_mode = access.require_local_mode
    requirement_amendment = access.requirement_amendment
    sha = access.sha
    slicer = access.slicer
    state = access.state
    store = access.store
    store_file = access.store_file
    successor_review_base = access.successor_review_base
    unique_ids = access.unique_ids
    validate_store_declarations = access.validate_store_declarations
    with_read_policy = access.with_read_policy
    require(expected_sha256 is None or (draft is None and isinstance(expected_sha256, str)
            and len(expected_sha256) == 64 and all(char in "0123456789abcdef" for char in expected_sha256)),
            "Invalid expected contract hash")
    if draft is None and (inherited_policy or expected_sha256 is not None):
        require(isinstance(path, (str, Path)) and Path(path).is_absolute(), f"Missing absolute file: {path}")
        path = Path(path)
        guarded = state.guard_excluded_paths(path, inherited_policy, pinned=bool(inherited_policy))
        if not inherited_policy:
            guarded = guarded.resolve()
        try:
            with state.capture_open(guarded) as handle:
                contract_bytes = handle.read()
        except OSError as error:
            raise ValueError(f"Missing absolute file: {path}") from error
        require(expected_sha256 is None or hashlib.sha256(contract_bytes).hexdigest() == expected_sha256,
                "Contract changed before validation")
        value = json.loads(contract_bytes.decode("utf-8"))
    else:
        path = absolute_file(path) if draft is None else Path(path).absolute()
        value = state.load(path) if draft is None else copy.deepcopy(draft)
    archived_plan = False
    require(isinstance(value, dict), "Contract must be an object")
    require(bootstrap_source is None or (draft is not None and value.get("workflow") == "ship"
            and isinstance(bootstrap_source, bytes)), "Bootstrap source is only valid for a ship draft")
    require("slicer_draft" not in value or (slicer_draft and draft is not None and value["slicer_draft"] is True),
            "Slicer draft is not a lifecycle contract")
    require(not {"_amendment", "_fix_amendments", "_contract_path", "_read_policy", "_setup_replacements", "_pending_replacement", "_archive", "_expected_contract_sha256"} & value.keys(),
            "Contract cannot define internal state")
    if inherited_policy:
        value = with_read_policy(value, inherited_policy)
    if expected_sha256 is not None:
        value["_expected_contract_sha256"] = expected_sha256
    repos = contract_rules.validate_contract_header(value, path, state=state, require=require, version=VERSION)
    guard_path(path, value)
    closure_path = guard_path(path.parent / "setup-replacement.json", value)
    require(not guarded_exists(closure_path, value),
            "This setup run has been replaced")
    for repo in repos:
        require(guard_path(value["repo_paths"][repo], value).is_dir(), f"Missing absolute repo path: {repo}")
    if "initialize_all_repos" in value:
        require(type(value["initialize_all_repos"]) is bool, "initialize_all_repos must be boolean")
        if value["initialize_all_repos"]:
            require(len(repos) > 1 and isinstance(value.get("autonomy"), dict),
                    "Early repository initialization requires multi-repo autonomy")
            require(not value.get("from_review") and (not value.get("slice_schedules") or value.get("independent_repos")),
                    "Early repository initialization requires original implementations and independent sliced repositories")
    if "independent_repos" in value:
        require(type(value["independent_repos"]) is bool, "independent_repos must be boolean")
        if value["independent_repos"]:
            require(len(repos) > 1, "Independent execution requires multiple repositories")
            require(not value.get("cross_repo_contracts"), "Independent repositories cannot have cross-repo contracts")
            require(not value.get("external_stores"), "Independent repositories cannot share external stores")
            policies = read_policy(value)
            roots = []
            for repo in repos:
                root = state.guard_excluded_paths(Path(value["repo_paths"][repo]), policies, pinned=bool(policies))
                roots.append(root if policies else root.resolve())
            require(not any(left.is_relative_to(right) or right.is_relative_to(left)
                            for index, left in enumerate(roots) for right in roots[index + 1:]),
                    "Independent repository roots cannot overlap")
    validate_store_declarations(value, path.parent)
    if "legacy_repair_recovery" in value:
        approvals = value["legacy_repair_recovery"]
        require("setup_replacement" in value and isinstance(approvals, list) and approvals,
                "Legacy repair approval needs a setup replacement")
        legacy_repair_evidence(value, approvals, verify_observations=True)
    continuity, work_items = continuity_declarations(value)
    if "original_review_base" in value:
        base = value["original_review_base"]
        require(isinstance(base, dict) and base.get("repo") in repos,
                "Original review base belongs to an unknown repository")
        for field in ("initial_manifest", "first_touch_baseline"):
            require(isinstance(base.get(field), str) and Path(base[field]).is_absolute(),
                    f"Original review base needs an absolute {field}")
        repo_sources = [item for item in continuity if item.get("repo") == base["repo"]
                        and item.get("slice_id") is None]
        slice_sources = [item for item in continuity if item.get("repo") == base["repo"]
                         and item.get("slice_id") is not None]
        require((len(repo_sources) == 1 and "recovery_sources" not in repo_sources[0])
                or (not repo_sources and slice_sources),
                "Original review base needs audited predecessor history")
    deliverables = value.get("deliverables", {})
    require(isinstance(deliverables, dict) and set(deliverables) <= set(repos), "Invalid deliverables")
    for repo, entries in deliverables.items():
        unique_ids(entries, "deliverables")
        paths = []
        for entry in entries:
            deliverable_path = entry.get("path")
            require(isinstance(deliverable_path, str) and Path(deliverable_path).is_absolute(), "Deliverable needs an absolute path")
            paths.append(deliverable_path)
            if "required_at" in entry:
                required_at = entry["required_at"]
                require(isinstance(required_at, dict) and (required_at == {"scope": "repo"}
                        or (set(required_at) == {"scope", "slice_id"} and required_at["scope"] == "slice")),
                        "Invalid deliverable required_at")
                if required_at["scope"] == "slice":
                    state.relative_path(required_at["slice_id"])
                store.absolute_path(deliverable_path)
            if "store" in entry:
                require("required_at" in entry, "STORE deliverable needs explicit required_at")
                store_file(value, deliverable_path, entry["store"])
            elif value.get("external_stores") or "required_at" in entry:
                guard_path(deliverable_path, value)
                require_local_mode(deliverable_path, value)
            criteria = entry.get("criterion_ids")
            require(isinstance(criteria, list) and criteria and len(criteria) == len(set(criteria)),
                    "Deliverable needs unique criterion IDs")
            require(all(any(c.get("id") == item and repo in c.get("repos", []) for c in value.get("criteria", []))
                        for item in criteria), "Unknown deliverable criterion")
        require(len(paths) == len(set(paths)), "Duplicate deliverable path")
    ids = contract_rules.validate_contract_criteria(value, repos, state=state, unique_ids=unique_ids)
    if value.get("independent_repos"):
        require(all(len(set(item["repos"])) == 1 for item in value["criteria"]),
                "Independent repositories cannot have cross-repo criteria")
    contract_rules.validate_contract_checks(value, repos, ids, state=state, unique_ids=unique_ids,
                                            store_file=store_file, guard_path=guard_path,
                                            require_local_mode=require_local_mode, check_command=check_command)
    access.repo_handoffs.validate(value, repos, state=state, read_policy=read_policy, require=require)
    required_slices = value.get("autonomous_slicing_required", [])
    require(isinstance(required_slices, list) and all(isinstance(item, str) for item in required_slices)
            and len(set(required_slices)) == len(required_slices) and set(required_slices) <= set(repos),
            "Invalid autonomous required slicing")
    if required_slices and draft is None:
        require(isinstance(value.get("autonomous_slicer_bindings"), dict),
                "Explicitly required slicing lacks an autonomous slicer binding")
    if value.get("autonomous_slicer_bindings") is not None:
        access.validate_autonomous_slicer(path, value, draft=draft is not None)
    if value["workflow"] == "ship":
        if not slicer_draft and not slicer.validate_binding(state, path, value, read_policy(value)):
            if bootstrap_source is None:
                snapshot = absolute_file(value.get("approved_snapshot"), value)
                require(snapshot.resolve().is_relative_to(path.parent.resolve()), "Approved snapshot must be frozen inside run directory")
                require(guarded_sha(snapshot, value) == value.get("plan_sha256"), "Approved snapshot hash mismatch")
            else:
                snapshot = value.get("approved_snapshot")
                require(isinstance(snapshot, str) and Path(snapshot) == path.parent / "approved-plan.md",
                        "Bootstrap snapshot must be the run-local approved plan")
                guard_path(snapshot, value)
                require(hashlib.sha256(bootstrap_source).hexdigest() == value.get("plan_sha256"),
                        "Approved bootstrap source hash mismatch")
            plan_path = value.get("plan_path")
            if isinstance(plan_path, str) and Path(plan_path).is_absolute() and not guarded_exists(Path(plan_path), value):
                require(draft is None and bootstrap_source is None, "Approved plan is missing")
                archived_plan = True
            else:
                require(guarded_sha(absolute_file(plan_path, value), value) == value["plan_sha256"],
                        "Approved plan changed before completion")
    else:
        require(not {"slicer_proposals", "slicer_telemetry"} & value.keys(), "Slicer requires a ship contract")
        brief = value.get("acceptance", {})
        for field in ("original_scenario", "expected_behavior", "non_goals"):
            state.text(brief.get(field), field)
        require(brief.get("mode") in {"reproduced-bug", "improvement", "unavailable-baseline", "scenario-probe"},
                "Invalid fix acceptance mode")
        scenario_ids = set(brief.get("criterion_ids", []))
        mandatory_ids = {c["id"] for c in value["criteria"] if c["mandatory"]}
        require(scenario_ids and scenario_ids <= mandatory_ids, "Fix scenario needs mandatory acceptance criteria")
        if brief["mode"] == "scenario-probe":
            require(value.get("autonomy") is not None, "Scenario probes require autonomous authorization")
            require(not value.get("from_review"), "Scenario probes require an original implementation")
            criteria = [criterion for criterion in value["criteria"] if criterion["id"] in scenario_ids]
            require(all(criterion["kind"] == "empirical" for criterion in criteria),
                    "Scenario probes require empirical acceptance criteria")
            participants = {repo for criterion in criteria for repo in criterion["repos"]}
            probes = brief.get("scenario_probes")
            require(isinstance(probes, dict) and set(probes) == participants,
                    "Scenario probes must cover every participating repository")
            require("before_evidence" not in brief, "Scenario probes cannot predeclare before evidence")
            for probe in probes.values():
                scenario_observation().validate(probe)
                external = probe.get("external_input_stores", {})
                for input_path, store_name in external.items():
                    store_file(value, input_path, store_name)
                for input_path in set(probe.get("input_paths", [])) - set(external):
                    guard_path(input_path, value)
                    if value.get("external_stores"):
                        require_local_mode(input_path, value)
        if brief["mode"] == "unavailable-baseline":
            state.text(brief.get("reason"), "unavailable baseline reason")
    if value["workflow"] == "ship" and len(repos) == 1:
        events = history(path.parent / repos[0], value)
        registrations = [(i, event) for i, (_, _, event) in enumerate(events) if event.get("amendment_applied")]
        value["_amendments"] = []
        for position, (i, registration) in enumerate(registrations):
            require(i > 0, "Amendment registration must follow initialization")
            end = registrations[position + 1][0] if position + 1 < len(registrations) else len(events)
            require(all(e.get("amendment_path") == registration.get("amendment_path")
                        and e.get("amendment_sha256") == registration.get("amendment_sha256")
                        for _, _, e in events[i:end]), "Amendment history changed")
            if position == 0:
                require(all(not e.get("amendment_path") and not e.get("amendment_sha256")
                            for _, _, e in events[:i]), "Amendment history changed")
            a_path = registration["amendment_path"]
            require(sha(absolute_file(a_path, value)) == registration.get("amendment_sha256")
                    and registration.get("artifact_hashes", {}).get(a_path) == registration["amendment_sha256"],
                    "Amendment seal mismatch")
            a = requirement_amendment(value, path, a_path, events[i - 1][1])
            change = a["changes"][0]
            item = next(c for c in value["criteria"] if c["id"] == change["criterion_id"])
            item["requirement"] = change["new_requirement"]
            item["verification"] = change["new_verification"]
            if "new_environment" in change:
                item["environment"] = change["new_environment"]
            if "new_data_scope" in change:
                item["data_scope"] = change["new_data_scope"]
            value["_amendments"].append({"path": a_path, "sha256": registration["amendment_sha256"],
                                         "criterion_id": change["criterion_id"]})
        if value["_amendments"]:
            value["_amendment"] = value["_amendments"][-1]
    value["_contract_path"] = str(path)
    value["_setup_replacements"] = replacement_chain(value, path, pending=pending_replacement)
    if pending_replacement is not None:
        value["_pending_replacement"] = True
    for repo in repos:
        entries = value.get("deliverables", {}).get(repo, [])
        if not slicer_draft and any(delivery_scope(entry) and delivery_scope(entry)["scope"] == "slice"
                                    for entry in entries):
            declaration = value.get("slice_schedules", {}).get(repo)
            require(isinstance(declaration, dict), "Slice deliverable needs an approved slice schedule")
            checked_slice_schedule(value, repo, declaration.get("path"), lineage_cache=lineage_cache)
    for item in continuity:
        repo, slice_id = item["repo"], item.get("slice_id")
        if slice_id is None and not history(path.parent / repo, value):
            require(all(continuity_history_seals(item)), "New successor requires source history SHA-256")
        lineage = GateFixLineage(value, repo, lineage_cache) if slice_id is None else None
        budget_continuity(value, repo, path, slice_id, gate_lineage=lineage)
    related_repos = set(work_items) | {item["repo"] for item in continuity if item.get("slice_id") is None}
    for repo in sorted(related_repos):
        check_related_budgets(value, repo, path, excluded_related_runs=excluded_related_runs,
                              related_inputs=related_inputs, lineage_cache=lineage_cache)
    if value.get("original_review_base") is not None:
        base = value["original_review_base"]
        successor_review_base(value, base["repo"], path, None, base["first_touch_baseline"],
                              lineage_cache=lineage_cache)
    if value["workflow"] == "fix" and draft is None:
        value["_fix_amendments"] = fix_amendment_records(path, value)
        for registration in value["_fix_amendments"]:
            value["criteria"].extend(copy.deepcopy(registration["criteria"]))
    if archived_plan:
        value["_archive"] = access.verify_archived_plan(path, value)
    return value
