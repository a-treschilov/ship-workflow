"""Audit and publish setup replacement transactions."""

from contextlib import ExitStack
from pathlib import Path
import copy
import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
from typing import Any, NamedTuple


class SetupReplacementAccess(NamedTuple):
    GateFixLineage: Any
    VERSION: Any
    absolute_file: Any
    budget_continuity: Any
    check_gate_sources_current: Any
    checked_slice_schedule: Any
    contract: Any
    declared_read_policy: Any
    guard_path: Any
    guarded_bytes: Any
    guarded_exists: Any
    guarded_load: Any
    guarded_names: Any
    guarded_resolve: Any
    guarded_sha: Any
    json_bytes: Any
    publish_once: Any
    read_policy: Any
    require: Any
    reserve_predecessors: Any
    setup_history: Any
    state: Any
    successor_review_base: Any
    validate_store_roots: Any
    with_read_policy: Any










def replace_setup(contract_path, draft_path, reason, *, bootstrap_policy, check=False, expected_check=None, policy_sha256=None, policy_path=None, excluded_related_runs=(), legacy_recovery=(), access):
    GateFixLineage = access.GateFixLineage
    VERSION = access.VERSION
    absolute_file = access.absolute_file
    budget_continuity = access.budget_continuity
    check_gate_sources_current = access.check_gate_sources_current
    checked_slice_schedule = access.checked_slice_schedule
    contract = access.contract
    declared_read_policy = access.declared_read_policy
    guard_path = access.guard_path
    guarded_bytes = access.guarded_bytes
    guarded_exists = access.guarded_exists
    guarded_load = access.guarded_load
    guarded_names = access.guarded_names
    guarded_resolve = access.guarded_resolve
    guarded_sha = access.guarded_sha
    json_bytes = access.json_bytes
    publish_once = access.publish_once
    read_policy = access.read_policy
    require = access.require
    reserve_predecessors = access.reserve_predecessors
    setup_history = access.setup_history
    state = access.state
    successor_review_base = access.successor_review_base
    validate_store_roots = access.validate_store_roots
    with_read_policy = access.with_read_policy
    state.text(reason, "setup replacement reason")
    require(check or not excluded_related_runs, "Excluding related runs requires check mode")
    for run in excluded_related_runs:
        state.relative_path(run)
        require("/" not in run, "Excluded related run must be a run directory name")
    old_path = Path(contract_path).absolute()
    draft_path = Path(draft_path).absolute()
    require(old_path.name == "contract.json" and draft_path.name == "replacement-contract.json"
            and draft_path.parent.name == "inputs", "Invalid replacement paths")
    new_root = draft_path.parent.parent
    new_path = new_root / "contract.json"
    require(old_path.parent != new_root and old_path.parent.parent.parent == new_root.parent.parent,
            "Replacement runs must belong to the same project")
    if excluded_related_runs:
        project = new_root.parent.parent
        bootstrap_policy = (*bootstrap_policy,
                            (str(project / ".ship-runs"), tuple(excluded_related_runs)),
                            (str(project / ".fix-runs"), tuple(excluded_related_runs)))
    state.guard_excluded_paths(old_path, bootstrap_policy, pinned=bool(bootstrap_policy))
    state.guard_excluded_paths(draft_path, bootstrap_policy, pinned=bool(bootstrap_policy))
    old_bytes = guarded_bytes(old_path, {"_read_policy": bootstrap_policy})
    initial_old = json.loads(old_bytes)
    require(isinstance(initial_old, dict), "Invalid replaced contract")
    old_policy = declared_read_policy(initial_old)
    state.guard_excluded_paths(draft_path, old_policy, pinned=bool(old_policy))
    draft_bytes = guarded_bytes(draft_path, {"_read_policy": (*bootstrap_policy, *old_policy)})
    initial_draft = json.loads(draft_bytes)
    require(isinstance(initial_draft, dict), "Invalid replacement draft")
    draft_policy = declared_read_policy(initial_draft)
    supplied = {(root, path) for root, paths in bootstrap_policy for path in paths}
    required = {(root, path) for root, paths in (*old_policy, *draft_policy) for path in paths}
    require(required <= supplied, "Bootstrap read policy omits a contract exclusion")
    if policy_path is not None:
        state.guard_excluded_paths(policy_path, bootstrap_policy, pinned=bool(bootstrap_policy))
    input_hashes = {str(path): hashlib.sha256(data).hexdigest()
                    for path, data in ((old_path, old_bytes), (draft_path, draft_bytes))}
    if policy_path is not None:
        input_hashes[str(policy_path)] = policy_sha256

    def verify_replacement_inputs(value, *, locking=False):
        for path, expected in input_hashes.items():
            label = "read policy" if policy_path is not None and path == str(policy_path) else "input"
            when = "while acquiring locks" if locking else "during check"
            require(guarded_sha(path, value) == expected, f"Replacement {label} changed {when}: {path}")

    guard_path(old_path, {"_read_policy": draft_policy})
    combined = with_read_policy(initial_old, (*draft_policy, *bootstrap_policy))
    for path in (old_path, old_path.parent, draft_path, new_root, new_path):
        state.guard_excluded_paths(path, read_policy(combined), pinned=bool(read_policy(combined)))
    policies = read_policy(combined)
    lock_roots = set()
    for path in (old_path.parent, new_root):
        guarded_root = state.guard_excluded_paths(path, policies, pinned=bool(policies))
        lock_roots.add(guarded_root if policies else guarded_root.resolve())
    for item in initial_draft.get("budget_continuity", []):
        references = (item.get("recovery_sources") if "recovery_sources" in item
                      else [{"contract_path": item.get("source_contract_path")}])
        require(isinstance(references, list), "Invalid predecessor sources")
        for reference in references:
            source = absolute_file(reference.get("contract_path"), combined)
            guarded_root = state.guard_excluded_paths(source.parent, read_policy(combined), pinned=bool(read_policy(combined)))
            lock_roots.add(guarded_root if policies else guarded_root.resolve())
    preliminary = with_read_policy(initial_draft, read_policy(combined))
    preliminary_error = None
    try:
        for repo in preliminary.get("repos", []):
            lineage = GateFixLineage(preliminary, repo)
            budget_continuity(preliminary, repo, new_path, gate_lineage=lineage)
            for (source, _, inherited_policy), (_, _, _, cached_source) in lineage.cache.items():
                combined_policy = (*inherited_policy, *read_policy(cached_source))
                require({(root, path) for root, paths in combined_policy for path in paths} <= supplied,
                        "Bootstrap read policy omits a predecessor exclusion")
                guarded_root = state.guard_excluded_paths(source.parent, read_policy(combined), pinned=bool(policies))
                lock_roots.add(guarded_root if policies else guarded_root.resolve())
            for item in preliminary.get("budget_continuity", []):
                if item.get("repo") != repo or item.get("slice_id") is None:
                    continue
                budget_continuity(preliminary, repo, new_path, item["slice_id"])
                current = item
                inherited = read_policy(preliminary)
                while current:
                    source = absolute_file(current["source_contract_path"], {"_read_policy": inherited})
                    source_value = with_read_policy(guarded_load(source, {"_read_policy": inherited}), inherited)
                    inherited = read_policy(source_value)
                    require({(root, path) for root, paths in inherited for path in paths} <= supplied,
                            "Bootstrap read policy omits a predecessor exclusion")
                    guarded_root = state.guard_excluded_paths(source.parent, inherited, pinned=bool(inherited))
                    lock_roots.add(guarded_root if inherited else guarded_root.resolve())
                    source_slice = current["source_slice_id"]
                    current = next((entry for entry in source_value.get("budget_continuity", [])
                                    if entry.get("repo") == repo and entry.get("slice_id") == source_slice), None)
    except (ValueError, OSError, KeyError, TypeError) as error:
        if not check or "read_excludes" in str(error) or "Bootstrap read policy" in str(error):
            raise
        preliminary_error = str(error)
    with ExitStack() as stack:
        for root in sorted(lock_roots, key=str):
            guarded_root = state.guard_excluded_paths(root, read_policy(combined), pinned=bool(read_policy(combined)))
            fd = os.open(guarded_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, fd)
            fcntl.flock(fd, fcntl.LOCK_EX)
            stack.callback(fcntl.flock, fd, fcntl.LOCK_UN)
        verify_replacement_inputs(combined, locking=True)
        draft = copy.deepcopy(initial_draft)
        old = initial_old
        require(not {"setup_replacement", "legacy_repair_recovery"} & draft.keys(),
                "Invalid replacement draft")
        if legacy_recovery:
            draft["legacy_repair_recovery"] = sorted(legacy_recovery, key=lambda reference: reference["path"])
        old = with_read_policy(old, (*declared_read_policy(draft), *bootstrap_policy))
        for path in (old_path, draft_path, new_path, new_root / "run.json"):
            guard_path(path, old)
        setup_blockers = []

        def setup_blocker(label, error):
            if not check:
                raise error
            setup_blockers.append({"check": label, "message": str(error)})

        try:
            require(old_path.parent.parent.name == f".{old.get('workflow')}-runs"
                    and new_root.parent.name == f".{draft.get('workflow')}-runs",
                    "Replacement requires standard workflow run directories")
        except ValueError as error:
            setup_blocker("run_locations", error)
        try:
            new_meta = guarded_load(new_root / "run.json", old)
            require(isinstance(new_meta, dict) and new_meta.get("schema_version") == VERSION
                    and new_meta.get("run_id") == new_root.name and new_meta.get("workflow") == draft.get("workflow")
                    and new_meta.get("repos") == draft.get("repos"), "Replacement run metadata mismatch")
            if draft.get("workflow") == "ship":
                require(new_meta.get("plan_path") == draft.get("plan_path"), "Replacement run plan mismatch")
        except (ValueError, OSError, KeyError, TypeError) as error:
            setup_blocker("successor_run_metadata", error)
        try:
            new_files = setup_history(new_path, with_read_policy(draft, read_policy(old)), require_telemetry=False)
        except (ValueError, OSError, KeyError, TypeError) as error:
            setup_blocker("successor_setup", error)
            new_files = None
        closure_path = old_path.parent / "setup-replacement.json"
        journal_path = guard_path(new_root / "inputs/setup-replacement-transaction.json", old)
        journal = guarded_load(journal_path, old) if guarded_exists(journal_path, old) else None
        temporary = None
        if journal is not None:
            require(isinstance(journal, dict) and journal.get("old_contract_path") == str(old_path)
                    and journal.get("new_contract_path") == str(new_path) and journal.get("reason") == reason,
                    "Conflicting replacement transaction")
            temporary = Path(journal.get("temporary_path", ""))
            require(temporary.parent == old_path.parent
                    and re.fullmatch(r"\.setup-replacement-[0-9a-f]{32}", temporary.name),
                    "Invalid replacement transaction temporary path")
            guard_path(temporary, old)
        try:
            files = setup_history(old_path, old, closed=guarded_exists(closure_path, old), transaction_temp=temporary)
        except (ValueError, OSError, KeyError, TypeError) as error:
            if not check:
                raise
            setup_blockers.append({"check": "original_setup", "message": str(error)})
            files = None
        if setup_blockers:
            budgets = {}
            if preliminary_error is not None:
                setup_blockers.append({"check": "predecessor_discovery", "message": preliminary_error})
            try:
                reserve_predecessors(draft, new_path, "0" * 64, old, diagnostics=setup_blockers,
                                     budget_results=budgets, audit_only=True,
                                     direct_only=preliminary_error is not None)
            except (ValueError, OSError, KeyError, TypeError) as error:
                setup_blockers.append({"check": "predecessors", "message": str(error)})
            raw = with_read_policy(draft, read_policy(old))
            try:
                validate_store_roots(raw)
            except (ValueError, OSError, KeyError, TypeError) as error:
                setup_blockers.append({"check": "external_stores", "message": str(error)})
            schedules = raw.get("slice_schedules", {})
            if not isinstance(schedules, dict):
                setup_blockers.append({"check": "slice_schedules", "message": "Invalid slice schedules"})
            else:
                for repo, declaration in schedules.items():
                    try:
                        require(isinstance(declaration, dict), "Invalid slice schedule declaration")
                        checked_slice_schedule(raw, repo, declaration.get("path"))
                    except (ValueError, OSError, KeyError, TypeError) as error:
                        setup_blockers.append({"check": "slice_schedule", "repo": repo, "message": str(error)})
            if excluded_related_runs:
                setup_blockers.append({"check": "related_runs", "message":
                                       "Related-run discovery is incomplete because runs were excluded",
                                       "excluded": sorted(set(excluded_related_runs))})
            return {"status": "blocked", "blockers": setup_blockers, "budgets": budgets,
                    "unverified": ["replacement contract", "publication and reservations"]}
        frozen_policy = read_policy(with_read_policy({}, bootstrap_policy))
        policy_roots = {f"root-{index}": root for index, (root, _) in enumerate(frozen_policy)}
        policy_excludes = {f"root-{index}": list(paths) for index, (_, paths) in enumerate(frozen_policy)}
        draft["inherited_read_policy"] = {"repo_paths": policy_roots, "read_excludes": policy_excludes}
        draft["setup_replacement"] = {"contract_path": str(old_path), "contract_sha256": guarded_sha(old_path, old),
                                      "reason": reason, "files": files}
        payload = json_bytes(draft)
        successor_hash = hashlib.sha256(payload).hexdigest()
        closure = {"schema_version": VERSION, "status": "replaced", "run_id": old["run_id"],
                   "workflow": old["workflow"], "replacement": draft["setup_replacement"],
                   "work_items": old["budget_work_items"], "repo_paths": old["repo_paths"],
                   "successor_run_id": draft["run_id"], "successor_contract_path": str(guarded_resolve(new_path, old)),
                   "successor_contract_sha256": successor_hash}
        closure_payload = json_bytes(closure)
        transaction = {"old_contract_path": str(old_path), "new_contract_path": str(new_path),
                       "reason": reason, "files": files, "closure_sha256": hashlib.sha256(closure_payload).hexdigest(),
                       "successor_sha256": successor_hash,
                       "temporary_path": str(temporary or old_path.parent / (".setup-replacement-" + secrets.token_hex(16)))}
        if journal is not None:
            require(journal == transaction, "Conflicting replacement transaction")
        else:
            temporary = Path(transaction["temporary_path"])
            guard_path(temporary, old)
            require(not guarded_exists(temporary, old), "Replacement temporary path already exists")
        pending = {"old": old_path, "closure": closure, "successor_sha256": successor_hash,
                   "closure_sha256": hashlib.sha256(closure_payload).hexdigest(), "temporary_path": temporary}
        blockers = []
        related_inputs = {}
        if preliminary_error is not None:
            blockers.append({"check": "predecessor_discovery", "message": preliminary_error})
        lineage_cache = {}
        try:
            if preliminary_error is not None:
                raise ValueError("Contract audit requires complete predecessor discovery")
            checked = contract(new_path, draft=draft, pending_replacement=pending, inherited_policy=read_policy(old),
                               excluded_related_runs=excluded_related_runs, related_inputs=related_inputs,
                               lineage_cache=lineage_cache)
        except (ValueError, OSError, KeyError, TypeError) as error:
            if not check:
                raise
            blockers.append({"check": "contract", "message": str(error)})
            checked = with_read_policy(draft, read_policy(old))
        try:
            validate_store_roots(checked)
        except (ValueError, OSError, KeyError, TypeError) as error:
            if not check:
                raise
            blockers.append({"check": "external_stores", "message": str(error)})
        schedules = checked.get("slice_schedules", {})
        if check and not isinstance(schedules, dict):
            blockers.append({"check": "slice_schedules", "message": "Invalid slice schedules"})
            schedules = {}
        for repo, declaration in schedules.items():
            try:
                require(isinstance(declaration, dict), "Invalid slice schedule declaration")
                checked_slice_schedule(checked, repo, declaration.get("path"), lineage_cache=lineage_cache)
            except (ValueError, OSError, KeyError, TypeError) as error:
                if not check:
                    raise
                blockers.append({"check": "slice_schedule", "repo": repo, "message": str(error)})
        checked_inputs = {}
        checked_dirs = {}
        if not blockers and checked.get("workflow") == "ship":
            checked_inputs.update({checked[field]: checked["plan_sha256"] for field in ("approved_snapshot", "plan_path")})
        for repo, declaration in schedules.items():
            if isinstance(declaration, dict) and isinstance(declaration.get("path"), str) and "sha256" in declaration:
                if not blockers:
                    checked_inputs[declaration["path"]] = declaration["sha256"]
        budget_results = {}
        try:
            reservations = reserve_predecessors(draft, new_path, successor_hash, old,
                                               diagnostics=blockers if check else None,
                                               checked_inputs=checked_inputs,
                                               budget_results=budget_results if check else None,
                                               lineage_cache=lineage_cache, audit_only=preliminary_error is not None,
                                               direct_only=preliminary_error is not None, checked_dirs=checked_dirs)
        except (ValueError, OSError, KeyError, TypeError) as error:
            if not check:
                raise
            blockers.append({"check": "predecessors", "message": str(error)})
            reservations = []
        for target, _, predecessor in reservations:
            guarded_root = state.guard_excluded_paths(target.parent.parent, read_policy(predecessor),
                                                       pinned=bool(read_policy(predecessor)))
            require((guarded_root if read_policy(predecessor) else guarded_root.resolve()) in lock_roots,
                    "Predecessor lineage changed while acquiring locks")
        publication_inputs = {}
        for path, expected, writer in ((closure_path, closure_payload, old), (new_path, payload, checked)):
            exists = guarded_exists(path, writer)
            actual = guarded_bytes(path, writer) if exists else None
            publication_inputs[str(path)] = hashlib.sha256(actual).hexdigest() if actual is not None else None
            if exists and actual != expected:
                message = f"Conflicting replacement artifact: {path}"
                if not check:
                    raise ValueError(message)
                blockers.append({"check": "publication", "message": message})
        check_gate_sources_current(lineage_cache)
        if not blockers and checked.get("original_review_base"):
            base = checked["original_review_base"]
            successor_review_base(checked, base["repo"], new_path, None, base["first_touch_baseline"],
                                  lineage_cache=lineage_cache)
        if not blockers:
            require(setup_history(new_path, with_read_policy(draft, read_policy(old)),
                                  require_telemetry=False) == new_files,
                    "Successor setup changed during replacement check")
            require(setup_history(old_path, old, closed=guarded_exists(closure_path, old),
                                  transaction_temp=temporary) == files,
                    "Original setup changed during replacement check")
            for path, expected in publication_inputs.items():
                actual = guarded_sha(path, old) if guarded_exists(path, old) else None
                require(actual == expected, f"Replacement artifact changed during check: {path}")
        for path, expected in checked_inputs.items():
            actual = guarded_sha(path, old) if guarded_exists(path, old) else None
            require(actual == expected, f"Replacement or predecessor input changed during check: {path}")
        for directory, expected in checked_dirs.items():
            names = guarded_names(directory, old)
            require(tuple(name for name in names if name.endswith(".json")) == expected,
                    f"Predecessor telemetry changed during replacement check: {directory}")
        for path, expected in related_inputs.items():
            actual = guarded_sha(path, old) if guarded_exists(path, old) else None
            require(actual == expected, f"Related contract changed during replacement check: {path}")
        verify_replacement_inputs(old)
        check_hash = state.digest({"inputs": input_hashes, "reason": reason,
                                   "policy": bootstrap_policy, "policy_sha256": policy_sha256,
                                   "old_files": files, "new_files": new_files,
                                   "checked_inputs": checked_inputs, "checked_telemetry": checked_dirs,
                                   "related_inputs": related_inputs,
                                   "publication_inputs": publication_inputs})
        if check:
            if excluded_related_runs:
                blockers.append({"check": "related_runs", "message":
                                 "Related-run discovery is incomplete because runs were excluded",
                                 "excluded": sorted(set(excluded_related_runs))})
            if blockers:
                return {"status": "blocked", "blockers": blockers, "budgets": budget_results}
            return {"status": "ready", "blockers": [], "check_sha256": check_hash, "budgets": budget_results}
        if expected_check is not None:
            require(expected_check == check_hash, "Replacement checked inputs changed")
        if journal is None:
            publish_once(journal_path, json_bytes(transaction), old)
        for target, reservation_payload, predecessor in reservations:
            publish_once(target, reservation_payload, predecessor)
        if guarded_exists(temporary, old):
            parent = guarded_resolve(temporary.parent, old)
            with state.open_directory(parent) as fd:
                info = os.stat(temporary.name, dir_fd=fd, follow_symlinks=False)
                require(stat.S_ISREG(info.st_mode), "Invalid replacement transaction temporary file")
                os.unlink(temporary.name, dir_fd=fd)
        for path, expected, writer in ((closure_path, closure_payload, old), (new_path, payload, checked)):
            if guarded_exists(path, writer):
                require(guarded_bytes(path, writer) == expected, f"Conflicting replacement artifact: {path}")
            else:
                publish_once(path, expected, writer, temporary_path=temporary if path == closure_path else None)
        return {"status": "replaced", "closure_path": str(closure_path), "contract_path": str(new_path)}
