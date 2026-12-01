"""Versioned workflow validation; never executes checks or launches agents."""

from datetime import datetime, timezone
import copy
from contextlib import contextmanager, ExitStack
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import stat
import subprocess

import importlib.util

_spec = importlib.util.spec_from_file_location("workflow_state_helpers", Path(__file__).with_name("ship_state.py"))
state = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(state)
_spec = importlib.util.spec_from_file_location("workflow_store", Path(__file__).with_name("ship_store.py"))
store = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(store)
_spec = importlib.util.spec_from_file_location("workflow_slicer", Path(__file__).with_name("ship_slicer.py"))
slicer = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(slicer)


def _load_internal(name):
    """Load a bundled domain module beside the installed helper directory."""
    path = Path(__file__).resolve().parent.parent / "lib" / (name + ".py")
    spec = importlib.util.spec_from_file_location("workflow_" + name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


scope = _load_internal("scope")
glob_regex = scope.glob_regex
in_scope = scope.in_scope
contract_rules = _load_internal("contract_rules")
gate_lineage = _load_internal("gate_lineage")
predecessor_telemetry = _load_internal("predecessor_telemetry")
predecessor_phases = _load_internal("predecessor_phases")
slice_history = _load_internal("slice_history")
recovery_reservation = _load_internal("recovery_reservation")
recovery_dependencies = _load_internal("recovery_dependencies")
review_budget_rules = _load_internal("review_budget")
budget_continuity_rules = _load_internal("budget_continuity")
related_runs = _load_internal("related_runs")
lifecycle_rules = _load_internal("lifecycle_rules")
transition_inputs = _load_internal("transition_inputs")
repo_edits = _load_internal("repo_edits")
evidence_proofs = _load_internal("evidence_proofs")
phase_events = _load_internal("phase_events")
guarded_artifacts = _load_internal("guarded_artifacts")
history_reader = _load_internal("history_reader")
_artifact_access = guarded_artifacts.GuardedArtifacts(state)
sha = _artifact_access.sha
read_policy = _artifact_access.read_policy
declared_read_policy = _artifact_access.declared_read_policy
with_read_policy = _artifact_access.with_read_policy
guard_path = _artifact_access.guard_path
guarded_resolve = _artifact_access.guarded_resolve
run_local_evidence_path = _artifact_access.run_local_evidence_path
require_writable_run = _artifact_access.require_writable_run
guarded_entries = _artifact_access.guarded_entries
guarded_names = _artifact_access.guarded_names
guarded_sha = _artifact_access.guarded_sha
guarded_load = _artifact_access.guarded_load
guarded_bytes = _artifact_access.guarded_bytes
guarded_exists = _artifact_access.guarded_exists
absolute_file = _artifact_access.absolute_file
require_local_mode = _artifact_access.require_local_mode
scope_input = _artifact_access.scope_input
repo_read_excludes = _artifact_access.repo_read_excludes
run_local_path = _artifact_access.run_local_path
checked_local_artifact = _artifact_access.checked_local_artifact
canonical_run_artifact = _artifact_access.canonical_run_artifact
local_snapshot_source = _artifact_access.local_snapshot_source
snapshot_reads_pinned = _artifact_access.snapshot_reads_pinned
local_digest = _artifact_access.local_digest
store_bindings = _load_internal("store_bindings")
repo_history = _load_internal("repo_history")
_store_bindings = store_bindings.StoreBindings(state, store, _artifact_access)
excluded_guard = _store_bindings.excluded_guard
store_file = _store_bindings.store_file
validate_store_declarations = _store_bindings.validate_store_declarations
validate_store_roots = _store_bindings.validate_store_roots

# Why a phase ended; unknown is a legitimate answer and must never be inferred from duration.
END_REASONS = state.END_REASONS
timestamp = state.timestamp
UNSPECIFIED_DELIVERY = evidence_proofs.UNSPECIFIED_DELIVERY
VERSION = lifecycle_rules.VERSION
GATE_FIX_LIMIT = lifecycle_rules.GATE_FIX_LIMIT
TERMINAL = lifecycle_rules.TERMINAL
EDITS = lifecycle_rules.EDITS
TRANSITIONS = lifecycle_rules.TRANSITIONS
SLICE_TRANSITIONS = lifecycle_rules.SLICE_TRANSITIONS
REVIEW_FIX_BUDGET = lifecycle_rules.REVIEW_FIX_BUDGET
GATE_FIX_BUDGET = lifecycle_rules.GATE_FIX_BUDGET
SLICE_REVIEW_FIX_BUDGET = lifecycle_rules.SLICE_REVIEW_FIX_BUDGET
check_inputs = _load_internal("check_inputs")
deliverables = _load_internal("deliverables")
evidence_bindings = _load_internal("evidence_bindings")
execution_references = evidence_bindings.execution_references
delivery_scope = deliverables.delivery_scope
staged_deliverables = deliverables.staged_deliverables
deliverable_scope_record = deliverables.deliverable_scope_record
_check_inputs = check_inputs.CheckInputs(state, _artifact_access, _store_bindings, store, VERSION)
snapshot_inputs = _check_inputs.snapshot_inputs
check_inputs_unchanged = _check_inputs.check_inputs_unchanged
external_input_rows = _check_inputs.external_input_rows
before_check_inputs = _check_inputs.before_check_inputs
after_check_inputs = _check_inputs.after_check_inputs


def require(value, message):
    state.require(value, message)


def unique_ids(entries, label):
    require(isinstance(entries, list), f"Missing {label}")
    ids = []
    for entry in entries:
        require(isinstance(entry, dict), f"Invalid {label} entry")
        state.text(entry.get("id"), label + " ID")
        ids.append(entry["id"])
    require(len(ids) == len(set(ids)), f"Duplicate {label} IDs")
    return set(ids)


def slice_capture_paths(value, repo, patterns):
    """Enumerate non-Git slice scope without opening excluded paths or following directories through symlinks."""
    root = guarded_resolve(value["repo_paths"][repo], value)
    tables = state.policy_tables(read_policy(value), pinned=True)
    names = source_names(value, repo)
    found = set()
    visited = set()
    for table in tables:
        if not table.root.is_relative_to(root):
            continue
        for exclusion in table.read_excludes:
            excluded = (table.root / exclusion).relative_to(root).as_posix()
            parts = excluded.split("/")
            ancestors = ["/".join(parts[:index]) for index in range(1, len(parts) + 1)]
            for pattern in patterns:
                prefix = "/".join(scope_prefix(pattern))
                require(not any(in_scope(path, [pattern], names) for path in ancestors)
                        and not (prefix and names.intersects(prefix, [excluded])),
                        "Slice write scope intersects read_excludes")

    def walk(directory):
        if directory in visited:
            return
        visited.add(directory)
        try:
            state.check_path_exclusions(directory, tables)
        except ValueError as error:
            if str(error) == "Path intersects read_excludes":
                return
            raise
        try:
            with state.open_directory(directory) as descriptor:
                with os.scandir(descriptor) as entries:
                    children = sorted(entry.name for entry in entries)
                for name in children:
                    path = directory / name
                    try:
                        state.check_path_exclusions(path, tables)
                    except ValueError as error:
                        if str(error) == "Path intersects read_excludes":
                            continue
                        raise
                    mode = os.stat(name, dir_fd=descriptor, follow_symlinks=False).st_mode
                    relative = path.relative_to(root).as_posix()
                    if stat.S_ISDIR(mode):
                        walk(path)
                    elif in_scope(relative, patterns, names):
                        found.add(relative)
        except FileNotFoundError:
            return

    for pattern in patterns:
        prefix = "/".join(scope_prefix(pattern))
        candidate = root / prefix if prefix else root
        if prefix and in_scope(prefix, [pattern], names):
            try:
                state.check_path_exclusions(candidate, tables)
                mode = state.capture_lstat(candidate).st_mode
            except FileNotFoundError:
                continue
            if not stat.S_ISDIR(mode):
                found.add(prefix)
                continue
        walk(candidate)
    return sorted(found)


def history_service():
    return history_reader.HistoryReader(state, _artifact_access, guarded_names)


def guarded_history(directory, value):
    return history_service().guarded_history(directory, value)


def setup_history(contract_path, value, *, closed=False, require_telemetry=True, transaction_temp=None):
    """Inspect all run artifacts before permitting a setup-only replacement."""
    root = Path(contract_path).parent
    policies = read_policy(value)
    pinned = bool(policies)
    state.guard_excluded_paths(root.absolute(), policies, pinned=pinned)
    files, telemetry, seals = {}, {}, []
    prohibited = {"evidence", "reviews", "review", "rounds", "batches", "budget-grants", "activity-started.json",
                  "completion.json"}
    def scan(directory_fd, directory):
        before = os.fstat(directory_fd)
        with os.scandir(directory_fd) as entries:
            names = sorted(entry.name for entry in entries)
        for name in names:
            path = directory / name
            state.guard_excluded_paths(path.absolute(), policies, pinned=pinned)
            info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            require(not stat.S_ISLNK(info.st_mode), f"Setup history contains a symlink: {path}")
            relative = path.relative_to(root)
            if closed and relative == Path("setup-replacement.json"):
                continue
            if transaction_temp is not None and path == transaction_temp:
                require(stat.S_ISREG(info.st_mode), "Invalid replacement transaction temporary file")
                continue
            if stat.S_ISDIR(info.st_mode):
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory_fd)
                try:
                    require(os.path.samestat(info, os.fstat(child)), "Setup directory changed during inspection")
                    scan(child, path)
                finally:
                    os.close(child)
                continue
            require(relative != Path("setup-replacement.json") and not any(part in prohibited for part in relative.parts)
                    and not re.fullmatch(r"state-\d+\.json", name),
                    f"Run contains lifecycle or work artifacts: {path}")
            require(stat.S_ISREG(info.st_mode), f"Unexpected setup artifact: {path}")
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
            with os.fdopen(fd, "rb") as handle:
                opened = os.fstat(handle.fileno())
                require(os.path.samestat(info, opened) and stat.S_ISREG(opened.st_mode),
                        "Setup artifact changed during inspection")
                content = handle.read() if path.suffix == ".json" else None
                digest = hashlib.sha256(content).hexdigest() if content is not None else hashlib.file_digest(handle, "sha256").hexdigest()
                after = os.fstat(handle.fileno())
                require((opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns)
                        == (after.st_size, after.st_mtime_ns, after.st_ctime_ns),
                        "Setup artifact changed during inspection")
            files[str(path)] = digest
            if relative.parts[0] == "telemetry":
                require(len(relative.parts) == 2 and path.suffix == ".json", "Invalid setup telemetry path")
                event = json.loads(content)
                require(isinstance(event, dict) and event.get("schema_version") == VERSION
                        and event.get("run_id") == value["run_id"] and event.get("workflow") == value["workflow"]
                        and event.get("repo") is None and event.get("phase") == "setup"
                        and event.get("event") in {"phase-start", "phase-end"}, "Non-setup telemetry exists")
                identifier = event.get("phase_id")
                require(isinstance(identifier, str) and re.fullmatch(r"setup-[A-Za-z0-9_.-]+", identifier),
                        "Invalid setup phase identifier")
                suffix = "start" if event["event"] == "phase-start" else "end"
                require(path.name == f"{identifier}-{suffix}.json", "Invalid setup telemetry filename")
                telemetry.setdefault(identifier, {})[suffix] = (path, event)
            elif path.suffix == ".json" and relative not in {Path("run.json"), Path("contract.json")}:
                try:
                    record = json.loads(content)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    schedules = value.get("slice_schedules", {})
                    declared = [item.get("path") for item in schedules.values() if isinstance(item, dict)] if isinstance(schedules, dict) else []
                    require(relative.parts[0] != "setup-seals" and str(path) in declared,
                            f"Cannot inspect malformed setup artifact: {path}")
                    lifecycle_states = (set(TRANSITIONS) - {None}) | TERMINAL | {"accepted", "reviewed-with-findings"}
                    status_pattern = rb'"status"\s*:\s*"(' + b"|".join(
                        re.escape(status.encode()) for status in sorted(lifecycle_states)) + rb')"'
                    require(re.search(status_pattern, content) is None,
                            f"Malformed setup artifact contains a work event: {path}")
                    continue
                if relative.parts[0] == "setup-seals":
                    require(len(relative.parts) == 2, "Invalid setup seal path")
                    seals.append((path, record))
                pending = [record]
                while pending:
                    item = pending.pop()
                    if isinstance(item, list):
                        pending.extend(item)
                    elif isinstance(item, dict):
                        is_event = item.get("run_id") == value["run_id"] or "event" in item
                        if is_event:
                            require(not ({"review_fix_count", "gate_fix_count", "budget_grant_applied", "original_agent_id",
                                          "author_agent_id", "review_path", "gate_evidence_paths", "gate_fix_budget",
                                          "review_budget"} & item.keys()),
                                    f"Run contains work or budget evidence: {path}")
                            status = item.get("status")
                            require(item.get("phase", "setup") == "setup"
                                    and (not isinstance(status, str) or status not in
                                         (set(TRANSITIONS) | TERMINAL | {"accepted", "reviewed-with-findings"})),
                                    f"Run contains a work event: {path}")
                        pending.extend(item.values())
        after = os.fstat(directory_fd)
        require((before.st_mtime_ns, before.st_ctime_ns) == (after.st_mtime_ns, after.st_ctime_ns),
                "Setup directory changed during inspection")

    guarded_root = guarded_resolve(root.absolute(), value)
    with state.open_directory(guarded_root) as root_fd:
        scan(root_fd, root)
    require(telemetry or not require_telemetry, "Run has no setup telemetry")
    for pair in telemetry.values():
        require("start" in pair, "Setup telemetry is missing its start")
        if "end" in pair:
            start, end = pair["start"], pair["end"]
            require(end[1].get("start_sha256") == files[str(start[0])]
                    and end[1].get("status") in {"passed", "failed"}
                    and all(start[1].get(key) == end[1].get(key) for key in
                            ("run_id", "workflow", "repo", "phase", "phase_id", "session_id"))
                    and timestamp(start[1].get("at")) <= timestamp(end[1].get("at")), "Invalid setup telemetry end")
    for path, seal in seals:
        require(isinstance(seal, dict) and seal.get("schema_version") == VERSION
                and seal.get("run_id") == value["run_id"] and seal.get("phase_id") in telemetry
                and path.name == seal["phase_id"] + ".json"
                and seal.get("contract_sha256") == files.get(str(contract_path)), "Setup contract seal mismatch")
    return dict(sorted(files.items()))


def replacement_chain(value, contract_path, *, pending=None):
    """Verify the immutable links back through replaced setup runs."""
    records, seen = [], {guarded_resolve(contract_path, value)}
    current, current_path = value, Path(contract_path).absolute()
    policy = read_policy(value)
    while current.get("setup_replacement") is not None:
        link = current["setup_replacement"]
        require(isinstance(link, dict) and set(link) == {"contract_path", "contract_sha256", "reason", "files"},
                "Invalid setup replacement declaration")
        state.text(link["reason"], "setup replacement reason")
        previous = absolute_file(link["contract_path"], {"_read_policy": policy})
        previous_identity = guarded_resolve(previous, {"_read_policy": policy})
        require(previous.name == "contract.json" and previous_identity not in seen,
                "Setup replacement cycle or invalid contract path")
        seen.add(previous_identity)
        require(guarded_sha(previous, {"_read_policy": policy}) == link["contract_sha256"], "Replaced contract SHA-256 mismatch")
        old = guarded_load(previous, {"_read_policy": policy})
        require(isinstance(old, dict) and old.get("schema_version") == VERSION
                and old.get("run_id") == previous.parent.name
                and old.get("workflow") == current.get("workflow")
                and old.get("repos") == current.get("repos"), "Setup replacement identity mismatch")
        old = with_read_policy(old, policy)
        policy = read_policy(old)
        guard_path(previous, old)
        meta_path = guard_path(previous.parent / "run.json", old)
        meta = guarded_load(meta_path, old)
        require(meta.get("schema_version") == VERSION and meta.get("run_id") == old["run_id"]
                and meta.get("workflow") == old["workflow"] and meta.get("repos") == old["repos"],
                "Replaced run metadata mismatch")
        for repo in old["repos"]:
            require(old.get("budget_work_items", {}).get(repo)
                    and old["budget_work_items"][repo] == current.get("budget_work_items", {}).get(repo),
                    "Setup replacement work item mismatch")
            state.text(old["budget_work_items"][repo], "setup replacement work item")
            old_repo = old.get("repo_paths", {}).get(repo)
            new_repo = current.get("repo_paths", {}).get(repo)
            require(isinstance(old_repo, str) and Path(old_repo).is_absolute()
                    and isinstance(new_repo, str) and Path(new_repo).is_absolute(),
                    "Setup replacement requires absolute repository paths")
            require(guarded_resolve(old_repo, old) == guarded_resolve(new_repo, old),
                    "Setup replacement repository mismatch")
        closure_path = guard_path(previous.parent / "setup-replacement.json", old)
        guard_path(current_path, old)
        pending_link = pending is not None and previous == pending["old"]
        successor_hash = pending["successor_sha256"] if pending_link else guarded_sha(current_path, old)
        closure = {"schema_version": VERSION, "status": "replaced", "run_id": old["run_id"],
                   "workflow": old["workflow"], "replacement": link,
                   "work_items": old["budget_work_items"], "repo_paths": old["repo_paths"],
                   "successor_run_id": current["run_id"], "successor_contract_path": str(guarded_resolve(current_path, old)),
                   "successor_contract_sha256": successor_hash}
        if pending_link:
            actual = pending["closure"]
        else:
            actual = guarded_load(closure_path, old)
        require(actual == closure and (pending_link or guarded_bytes(closure_path, old) == json_bytes(closure)),
                "Setup replacement closure mismatch")
        require(setup_history(previous, old, closed=True,
                              transaction_temp=pending.get("temporary_path") if pending_link else None)
                == link["files"], "Replaced setup artifacts changed")
        records.append({"run_id": old["run_id"], "reason": link["reason"],
                        "contract_path": str(previous), "contract_sha256": link["contract_sha256"],
                        "closure_path": str(closure_path), "closure_sha256":
                        (pending["closure_sha256"] if pending_link
                         else guarded_sha(closure_path, old)), "files": link["files"]})
        current, current_path = old, previous
    return records


def json_bytes(value):
    return (json.dumps(value, indent=2, ensure_ascii=True, sort_keys=True) + "\n").encode()


def publish_once(path, payload, value, *, temporary_path=None):
    policies = read_policy(value)
    path = state.guard_excluded_paths(path.absolute(), policies, pinned=bool(policies))
    temporary = state.guard_excluded_paths(temporary_path or path.parent / (".setup-replacement-" + secrets.token_hex(16)),
                                           policies, pinned=bool(policies))
    require(temporary.parent == path.parent, "Temporary file must share the destination directory")
    parent_path = guarded_resolve(path.parent, value)
    state.publish_once(parent_path / path.name, lambda handle: handle.write(payload), pinned=True,
                       temporary_path=parent_path / temporary.name, sync=True)


def mark_work_started(contract_path, repo=None):
    """Record that an external helper may perform work after releasing the run lock."""
    initial = state.load(contract_path)
    require(isinstance(initial, dict), "Invalid contract")
    root = guarded_resolve(contract_path, initial).parent
    state.guard_excluded_paths(root, read_policy(initial), pinned=bool(read_policy(initial)))
    with ExitStack() as stack:
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        stack.callback(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        stack.callback(fcntl.flock, fd, fcntl.LOCK_UN)
        value = guarded_load(contract_path, initial)
        require(value == initial, "Contract changed while acquiring the run lock")
        require_slicer_work(contract_path, value)
        closure = state.guard_excluded_paths(root / "setup-replacement.json", read_policy(value),
                                             pinned=bool(read_policy(value)))
        require(not guarded_exists(closure, value), "This setup run has been replaced")
        require_unreserved(value, contract_path, repo)
        marker = state.guard_excluded_paths(root / "activity-started.json", read_policy(value),
                                            pinned=bool(read_policy(value)))
        if not guarded_exists(marker, value):
            publish_once(marker, json_bytes({"schema_version": VERSION, "run_id": value.get("run_id", root.name),
                                             "contract_sha256": guarded_sha(contract_path, value)}), value)


@contextmanager
def prepare_run_artifact(contract_path, repo=None):
    value = state.load(contract_path)
    root = guarded_resolve(contract_path, value).parent
    policies = read_policy(value)
    state.guard_excluded_paths(root, policies, pinned=bool(policies))
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        current = guarded_load(contract_path, value)
        require(current == value, "Contract changed while acquiring the run lock")
        require_slicer_work(contract_path, value)
        require(not guarded_exists(root / "setup-replacement.json", value), "This setup run has been replaced")
        require_unreserved(value, contract_path, repo)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def require_unreserved(value, contract_path, repo=None):
    repos = [repo] if repo else value.get("repos", [])
    root = guarded_resolve(contract_path, value).parent
    for name in repos:
        state.relative_path(name)
        path = state.guard_excluded_paths(root / name / "successor-reservation.json",
                                          read_policy(value), pinned=bool(read_policy(value)))
        require(not guarded_exists(path, value), "Predecessor has been reserved for a successor")


def require_slicer_work(contract_path, value):
    path = Path(contract_path)
    policies = read_policy(value)
    if value.get("workflow") == "ship" and "slicer_draft" not in value:
        slicer.validate_binding(state, path, value, policies)
    slicer.require_setup(state, path, value, policies)


def legacy_repair_evidence(value, references, checked_inputs=None, *, verify_observations=False):
    """Read recovery declarations. The declarations themselves cannot certify observations."""
    records = {}
    for reference in references:
        require(isinstance(reference, dict) and set(reference) == {"path", "sha256", "allowed_signers"},
                "Invalid legacy repair evidence reference")
        path = absolute_file(reference["path"], value)
        data = guarded_bytes(path, value)
        digest = hashlib.sha256(data).hexdigest()
        require(digest == reference["sha256"], f"Legacy repair evidence SHA-256 mismatch: {path}")
        record = json.loads(data)
        require(isinstance(record, dict) and record.get("kind") == "ship-legacy-repair-recovery-v1",
                f"Invalid legacy repair evidence: {path}")
        signers = reference["allowed_signers"]
        require(isinstance(signers, dict) and set(signers) == {"path", "sha256"},
                "Legacy repair evidence needs a separately trusted allowed-signers file")
        if verify_observations:
            signer_path = absolute_file(signers["path"], value)
            require(guarded_sha(signer_path, value) == signers["sha256"],
                    f"Legacy repair allowed-signers SHA-256 mismatch: {signer_path}")
            observations = [attempt["host_observation"] for attempt in record["attempts"]]
            if record.get("settlement_observation") is not None:
                observations.append(record["settlement_observation"])
            for observation in observations:
                journal = absolute_file(observation["path"], value)
                require(guarded_sha(journal, value) == observation["sha256"],
                        f"Legacy host observation SHA-256 mismatch: {journal}")
                signature = absolute_file(observation["signature_path"], value)
                require(guarded_sha(signature, value) == observation["signature_sha256"],
                        f"Legacy host signature SHA-256 mismatch: {signature}")
        if checked_inputs is not None:
            require(checked_inputs.setdefault(str(path), digest) == digest, "Conflicting legacy repair evidence")
        require(str(path) not in records or records[str(path)][0] == digest, "Conflicting legacy repair approvals")
        records[str(path)] = (digest, record, signers)
    return records


def legacy_file_version(version):
    return isinstance(version, dict) and (
        version == {"kind": "missing"} or
        (set(version) == {"kind", "target"} and version["kind"] == "symlink" and isinstance(version["target"], str)) or
        (set(version) == {"kind", "sha256", "execute_bits"} and version["kind"] == "file"
         and isinstance(version["sha256"], str) and re.fullmatch(r"[0-9a-f]{64}", version["sha256"])
         and type(version["execute_bits"]) is int and version["execute_bits"] & ~0o111 == 0))


def legacy_observed_versions(observation, anchor, names):
    require(isinstance(observation, dict) and isinstance(observation.get("files"), dict)
            and observation.get("repo_path") == anchor["repo_path"] and "head" in observation
            and observation["head"] == anchor["head"],
            "legacy observation has a different source root or HEAD")
    payload = {key: observation[key] for key in ("repo_path", "head", "files")}
    require(observation.get("fingerprint") == state.digest(payload), "legacy observation fingerprint mismatch")
    files = names.files(observation["files"])
    require(len(files) == len(observation["files"]) and all(legacy_file_version(version) for version in files.values()),
            "legacy observation contains ambiguous paths or invalid file versions")
    return {path: version for path, version in files.items() if version != {"kind": "missing"}}


def verify_legacy_host_signature(old, data, recorder, reference, signers, checked_inputs):
    """Verify recorder provenance through an independently supplied OpenSSH trust file."""
    require(isinstance(recorder, str) and re.fullmatch(r"[A-Za-z0-9_.@-]+", recorder),
            "legacy observation lacks a recorder identity")
    with ExitStack() as stack:
        handles = []
        for path, expected in ((signers["path"], signers["sha256"]),
                               (reference["signature_path"], reference["signature_sha256"])):
            guarded = guarded_resolve(path, old)
            handle = stack.enter_context(state.capture_open(guarded))
            require(hashlib.file_digest(handle, "sha256").hexdigest() == expected,
                    f"legacy host signature or allowed-signers SHA-256 mismatch: {guarded}")
            handle.seek(0)
            handles.append((guarded, handle, expected))
        allow_fd, sig_fd = (handle.fileno() for _, handle, _ in handles)
        result = subprocess.run(["ssh-keygen", "-Y", "verify", "-f", f"/dev/fd/{allow_fd}", "-I", recorder,
                                 "-n", "ship-workflow-legacy-repair", "-s", f"/dev/fd/{sig_fd}"], input=data,
                                pass_fds=(allow_fd, sig_fd), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        require(result.returncode == 0, "legacy host observation is not signed by a trusted recorder")
        for path, handle, expected in handles:
            handle.seek(0)
            require(hashlib.file_digest(handle, "sha256").hexdigest() == expected,
                    f"legacy host signature input changed during verification: {path}")
            checked_inputs[str(path)] = expected


def legacy_host_observation(old, repo, root, declaration, pair, history_seals, signers, checked_inputs):
    _, start = pair["phase-start"]
    end_path, end = pair["phase-end"]
    reference = declaration.get("host_observation")
    require(isinstance(reference, dict) and set(reference) == {"path", "sha256", "signature_path", "signature_sha256"},
            "missing independently recorded host observation")
    path = run_local_evidence_path(reference["path"], root, old, "Legacy host observation")
    digest = reference["sha256"]
    # The predecessor must have sealed the observation, or a lifecycle event must
    # have sealed the phase-end that binds it. Approval of the recovery is not proof.
    checkpoint_bound = (end.get("checkpoint_path") == str(path) and end.get("checkpoint_sha256") == digest
                        and history_seals.get(guarded_resolve(end_path, old)) == declaration["end_sha256"])
    require(digest is not None and
            (history_seals.get(guarded_resolve(path, old)) == digest or checkpoint_bound),
            "host observation lacks an original lifecycle seal")
    data = guarded_bytes(path, old)
    require(hashlib.sha256(data).hexdigest() == digest, "sealed host observation SHA-256 mismatch")
    observation = json.loads(data)
    bound(old, repo, observation)
    require(observation.get("kind") == "ship-host-repair-observation-v1"
            and observation.get("phase_id") == start["phase_id"]
            and observation.get("slice_id") == start.get("slice_id")
            and observation.get("start_sha256") == declaration["start_sha256"]
            and observation.get("previous_state_sha256") == start["previous_state_sha256"]
            and observation.get("phase_status") == end["status"],
            "sealed host observation does not describe this dispatch and phase result")
    verify_legacy_host_signature(old, data, observation.get("recorder"), reference, signers, checked_inputs)
    checked_inputs[str(path)] = digest
    return observation


def legacy_settlement_observation(record, old, repo, terminal, accounted, accounted_hash,
                                  after_at, signers, checked_inputs):
    """Close the writer audit between the last phase and the charged state."""
    reference = record.get("settlement_observation")
    require(isinstance(reference, dict) and set(reference) == {"path", "sha256", "signature_path", "signature_sha256"},
            "legacy recovery lacks signed observations through the charged state")
    path = absolute_file(reference["path"], old)
    data = guarded_bytes(path, old)
    digest = hashlib.sha256(data).hexdigest()
    require(reference["sha256"] == digest, "legacy settlement observation SHA-256 mismatch")
    observation = json.loads(data)
    bound(old, repo, observation)
    require(observation.get("kind") == "ship-host-repair-settlement-v1"
            and observation.get("slice_id") == record.get("slice_id")
            and observation.get("repair_id") == record["repair_id"]
            and observation.get("dispatch_id") == terminal["dispatch_id"]
            and observation.get("phase_id") == terminal["phase_id"]
            and observation.get("end_sha256") == record["attempts"][-1]["end_sha256"]
            and observation.get("state_sha256") == accounted_hash
            and observation.get("source_fingerprint") == accounted["source_fingerprint"]
            and timestamp(observation.get("coverage_from")) == after_at
            and timestamp(observation.get("coverage_through")) == timestamp(accounted["at"])
            and observation.get("complete_write_coverage") is True and observation.get("writes") == [],
            f"Predecessor repair phase {terminal['phase_id']} lacks an observed quiet window through its charged state")
    verify_legacy_host_signature(old, data, observation.get("recorder"), reference, signers, checked_inputs)
    checked_inputs[str(path)] = digest


def legacy_repair_author(old, repo, slice_id, root, current, attempt, checked_inputs):
    author = attempt.get("actual_author")
    state.text(author, "observed repair author")
    handoff = attempt.get("author_handoff")
    if author == current:
        require(handoff is None, "unexpected author handoff")
        return current
    require(old.get("author_rotation") == "capsule" and isinstance(handoff, dict)
            and handoff.get("from_agent_id") == current and handoff.get("to_agent_id") == author,
            "observed repair author lacks an authorized capsule handoff")
    capsule_path = run_local_evidence_path(handoff.get("capsule_path"), root, old, "Legacy handoff capsule")
    data = guarded_bytes(capsule_path, old)
    digest = hashlib.sha256(data).hexdigest()
    require(digest == handoff.get("capsule_sha256"), "legacy handoff capsule hash mismatch")
    capsule = json.loads(data)
    bound(old, repo, capsule)
    source_path = run_local_evidence_path(capsule.get("manifest_path"), root, old, "Legacy handoff source")
    snapshot = manifest(old, repo, source_path)
    source_hash = guarded_sha(source_path, old)
    require(capsule.get("written_by") == current and capsule.get("slice_id") == slice_id
            and source_hash == handoff.get("manifest_sha256")
            and capsule.get("source_fingerprint") == snapshot["fingerprint"] == attempt["before"]["fingerprint"],
            "legacy handoff does not bind the authorized author and observed start source")
    checked_inputs[str(capsule_path)] = digest
    checked_inputs[str(source_path)] = source_hash
    return author


def legacy_amended_scope(source, old, repo, events, anchor_path, accounted, checked_inputs):
    """Bind work approved after the anchor and registered by the charged state."""
    path = accounted.get("scope_amendment_path")
    if path is None:
        return [], None
    path = run_local_evidence_path(path, source.parent, old, "Legacy repair scope amendment")
    amendment = guarded_load(path, old)
    require(guarded_resolve(amendment.get("previous_state_path"), old) == anchor_path,
            "legacy scope amendment belongs to a different predecessor state")
    digest = guarded_sha(path, old)
    require(accounted.get("artifact_hashes", {}).get(str(path)) == digest,
            "legacy scope amendment lacks a charged history seal")
    additions, artifacts = scope_amendment(source, old, repo, path, events,
                                           manifest(old, repo, accounted["initial_manifest"]))
    for artifact in artifacts:
        checked_inputs[str(artifact)] = guarded_sha(artifact, old)
    return additions, timestamp(amendment.get("approved_at"))


def reconcile_legacy_repair(record, old, repo, source, contract_hash, scopes, phase_pairs, phase_seals, histories,
                            signers, checked_inputs):
    """Return only the uncharged phases that the approved host observations account for."""
    bound(old, repo, record)
    require(guarded_resolve(record.get("contract_path"), old) == source and record.get("contract_sha256") == contract_hash,
            "legacy recovery predecessor contract mismatch")
    slice_id = record.get("slice_id")
    selected = next((scope for scope in scopes if scope["slice_id"] == slice_id), None)
    latest = record.get("latest_state")
    require(selected is not None and isinstance(latest, dict)
            and guarded_resolve(latest.get("path"), old) == Path(selected["state_path"])
            and latest.get("sha256") == selected["state_sha256"],
            "legacy recovery lacks the selected predecessor state binding")
    events = histories(slice_id)
    require(events and selected["state_path"] == str(events[-1][1])
            and guarded_sha(events[-1][1], old) == selected["state_sha256"],
            "legacy recovery predecessor state changed")
    referenced = {}
    for label in ("anchor", "accounted_state"):
        binding = record.get(label)
        if label == "accounted_state" and binding is None:
            continue
        require(isinstance(binding, dict), f"legacy recovery needs a {label} binding")
        expected_path = guarded_resolve(binding.get("path"), old)
        matches = [(index, event) for index, (_, path, event) in enumerate(events)
                   if expected_path == path and binding.get("sha256") == guarded_sha(path, old)]
        require(len(matches) == 1, f"legacy recovery has an invalid {label} binding")
        referenced[label] = matches[0]
    anchor_index, anchor = referenced["anchor"]
    action = record.get("action")
    require(action in {"gate-fix", "plan-gap", "review-fix"} and
            (slice_id is None or action == "review-fix"), "unsupported legacy repair action")
    counter = "gate_fix_count" if action == "gate-fix" else "review_fix_count"
    ordinal = "attempt" if action == "gate-fix" else "round"
    expected_ordinal = anchor.get(counter, 0) + 1 if ordinal == "attempt" else anchor.get("latest_review_round", 0)
    patterns = anchor.get("scope", [])
    approval_time = None
    accounted = referenced.get("accounted_state", (None, {}))[1]
    if (slice_id is None and action == "plan-gap" and accounted.get("scope_amendment_path")
            and accounted["scope_amendment_path"] != anchor.get("scope_amendment_path")):
        additions, approval_time = legacy_amended_scope(source, old, repo, events, events[anchor_index][1],
                                                        accounted, checked_inputs)
        patterns = [*patterns, *additions]
    if slice_id is not None:
        declaration = old["slice_schedules"][repo]
        schedule, _ = checked_slice_schedule(old, repo, declaration["path"])
        patterns = next(entry["write_scope"] for entry in schedule["slices"] if entry["id"] == slice_id)
    require(isinstance(patterns, list) and patterns, "legacy recovery lacks approved repair scope")
    anchor_manifest = event_manifest(old, repo, anchor)
    names = source_names(old, repo)
    exact_scope = names.keys(patterns) if slice_id is None else None
    current_author = (anchor.get("author_agent_id") if slice_id is not None else
                      anchor.get("current_author_agent_id") or anchor.get("original_agent_id"))
    state.text(current_author, "predecessor repair author")
    versions = legacy_observed_versions(anchor_manifest, anchor_manifest, names)
    initial_versions = dict(versions)
    attempts = record.get("attempts")
    require(isinstance(attempts, list) and attempts and all(isinstance(item, dict) for item in attempts),
            "legacy recovery lacks observed attempts")
    standalone = "accounted_state" not in referenced
    require(not standalone or len(attempts) == 1, "legacy recovery lacks a charged lifecycle event")
    state.text(record.get("repair_id"), "observed repair ID")
    last_end = timestamp(anchor["at"])
    first_start = None
    prior_dispatch = None
    snapshots = [(last_end, initial_versions)]
    uncharged = set()
    observed_ids = set()
    dispatches = set()
    prior_handoff = None
    history_seals = {guarded_resolve(path, old): digest for path, digest in events[-1][2].get("artifact_hashes", {}).items()}
    terminal_observation = None
    for index, declaration in enumerate(attempts):
        identifier = declaration.get("phase_id")
        try:
            require(isinstance(identifier, str) and identifier not in observed_ids
                    and identifier in phase_pairs, "missing or duplicate telemetry phase")
            observed_ids.add(identifier)
            pair = phase_pairs[identifier]
            require(set(pair) == {"phase-start", "phase-end"}, "open phase")
            start_path, start = pair["phase-start"]
            end_path, end = pair["phase-end"]
            phase_start, phase_end = timestamp(start["at"]), timestamp(end["at"])
            first_start = phase_start if first_start is None else first_start
            require(approval_time is None or approval_time <= first_start,
                    "legacy scope amendment was approved after the repair started")
            require(last_end <= phase_start <= phase_end <= datetime.now(timezone.utc),
                    "overlapping, future or out-of-order repair phases")
            previous_binding = record["anchor"]
            require(declaration.get("start_sha256") == end.get("start_sha256") == phase_seals[str(start_path)]
                    and declaration.get("end_sha256") == phase_seals[str(end_path)]
                    and all(boundary.get("repo") == repo and boundary.get("slice_id") == slice_id
                            and boundary.get("session_id") == start.get("session_id")
                            and guarded_resolve(boundary.get("previous_state_path"), old) ==
                            guarded_resolve(previous_binding["path"], old)
                            and boundary.get("previous_state_sha256") == previous_binding["sha256"]
                            and boundary.get("action") == action and boundary.get(ordinal) == expected_ordinal
                            and boundary.get("phase") == ("gate-fix" if action == "gate-fix" else "review-fix")
                            for boundary in (start, end)), "missing telemetry or predecessor state binding")
            attempt = legacy_host_observation(old, repo, source.parent, declaration, pair, history_seals,
                                              signers, checked_inputs)
            capsule_path = start.get("capsule_path")
            require(capsule_path == end.get("capsule_path"), "legacy repair telemetry capsule changed at phase-end")
            if capsule_path is not None and not standalone:
                handoff = attempt.get("author_handoff") or prior_handoff
                require(isinstance(handoff, dict) and capsule_path == handoff.get("capsule_path")
                        and all(boundary.get("capsule_sha256") in (None, handoff.get("capsule_sha256"))
                                and boundary.get("capsule_manifest_sha256") in (None, handoff.get("manifest_sha256"))
                                for boundary in (start, end)),
                        "host handoff conflicts with the original telemetry capsule")
            require(attempt.get("complete_write_coverage") is True
                    and timestamp(attempt.get("coverage_from")) == last_end
                    and timestamp(attempt.get("coverage_through")) == phase_end,
                    "host observation does not cover the entire repair phase and preceding gap")
            final = index + 1 == len(attempts)
            outcome = "not-started" if standalone else "submitted" if final else "unfinished"
            require(attempt.get("outcome") == outcome
                    and end.get("status") in ({"passed"} if outcome == "submitted"
                                              else {"failed", "blocked", "interrupted"}),
                    "cannot merge a completed repair or omit its charged lifecycle event")
            require(all(boundary.get("repair_source") is None for boundary in (start, end)),
                    "legacy recovery cannot replace native source observations")
            require(attempt.get("repair_id") == record["repair_id"]
                    and "resumes_dispatch_id" in attempt and attempt["resumes_dispatch_id"] == prior_dispatch,
                    "host evidence does not bind a continuation of the same repair")
            dispatch = attempt.get("dispatch_id")
            state.text(dispatch, "observed dispatch ID")
            require(dispatch not in dispatches, "host dispatch is reused")
            dispatches.add(dispatch)
            for field in ("tool_use_id", "request_id", "session_id"):
                require(all(boundary.get(field) in (None, attempt.get(field)) for boundary in (start, end)),
                        f"host evidence lacks {field} correlation")
            author = attempt.get("actual_author")
            changes = attempt.get("writes")
            require(isinstance(changes, list), "missing complete observed write sequence")
            if standalone:
                require("actual_author" in attempt and author is None and not changes
                        and attempt.get("author_handoff") is None,
                        "host evidence does not establish a failed launch without writes")
            before_at, after_at = timestamp(attempt.get("before_at")), timestamp(attempt.get("after_at"))
            require(phase_start <= before_at <= after_at <= phase_end, "invalid source observation times")
            before = legacy_observed_versions(attempt.get("before"), anchor_manifest, names)
            after = legacy_observed_versions(attempt.get("after"), anchor_manifest, names)
            require(before == versions, "observed start source does not match preceding source")
            if not standalone:
                current_author = legacy_repair_author(
                    old, repo, slice_id, source.parent, current_author, attempt, checked_inputs)
                if attempt.get("author_handoff") is not None:
                    prior_handoff = attempt["author_handoff"]
            versions = dict(before)
            for change in changes:
                require(isinstance(change, dict) and change.get("author") == author and
                        change.get("dispatch_id") == dispatch, "unattributed source write")
                at = timestamp(change.get("at"))
                require(before_at <= at <= after_at, "unordered source writes")
                before_at = at
                path = state.relative_path(change.get("path"))
                require(not names.excluded(path, include_ancestors=True),
                        f"observed write intersects read_excludes: {path}")
                key = names.key(path)
                require(key in exact_scope if exact_scope is not None else in_scope(path, patterns, names),
                        f"observed write outside approved scope: {path}")
                require("before" in change and "after" in change and versions.get(key) == change["before"]
                        and (change["after"] is None or
                             (legacy_file_version(change["after"]) and change["after"]["kind"] != "missing")),
                        f"unverified intermediate file version: {path}")
                if change["after"] is None:
                    versions.pop(key, None)
                else:
                    versions[key] = change["after"]
            require(versions == after, "observed writes do not reproduce the end source")
            if outcome != "submitted":
                require(not any(event.get("repair_phase_id") == identifier and
                                event.get("status") == "edited-unverified" for _, _, event in events),
                        "phase already accounts for a separate lifecycle repair")
                uncharged.add(identifier)
            else:
                terminal_observation = attempt
            last_end, prior_dispatch = phase_end, dispatch
            snapshots.append((last_end, after))
        except (ValueError, KeyError, TypeError) as error:
            raise ValueError(f"Predecessor repair phase {identifier}: {error}") from error
    end_of_window = last_end if standalone else timestamp(referenced["accounted_state"][1]["at"])
    for identifier, pair in phase_pairs.items():
        other = pair.get("phase-start", (None, {}))[1]
        if (identifier not in observed_ids and other.get("repo") in {None, repo}
                and other.get("phase") in {"implement", "review-fix", "gate-fix"}):
            other_at = timestamp(other["at"])
            other_end = pair.get("phase-end", (None, {}))[1].get("at")
            require(not (other_at <= end_of_window and (other_end is None or timestamp(other_end) >= first_start)),
                    f"Predecessor repair phase {identifier} overlaps legacy repair observations")
    if standalone:
        return uncharged, None
    final_index, accounted = referenced["accounted_state"]
    terminal = terminal_observation
    accepted_author = (accounted.get("author_agent_id") if slice_id is not None else
                       accounted.get("current_author_agent_id") or accounted.get("original_agent_id"))
    require(bool(uncharged) and final_index > anchor_index and timestamp(accounted["at"]) >= last_end
            and accounted.get("status") == "edited-unverified" and accounted.get("action") == action
            and accounted.get("repair_phase_id") == terminal["phase_id"]
            and accounted.get(counter, 0) == anchor.get(counter, 0) + 1
            and terminal["actual_author"] == accepted_author,
            f"Predecessor repair phase {terminal['phase_id']} lacks a matching charged lifecycle event")
    require(versions != initial_versions
            and versions == legacy_observed_versions(event_manifest(old, repo, accounted), anchor_manifest, names),
            f"Predecessor repair phase {terminal['phase_id']} lacks a matching charged source")
    legacy_settlement_observation(record, old, repo, terminal, accounted, record["accounted_state"]["sha256"],
                                  last_end, signers, checked_inputs)
    for _, _, event in events[anchor_index + 1:final_index]:
        at = timestamp(event["at"])
        require(event["status"] in {"blocked", "handoff"}
                and event.get(counter, 0) == anchor.get(counter, 0)
                and not any(timestamp(phase_pairs[item["phase_id"]]["phase-start"][1]["at"]) <= at <
                            timestamp(phase_pairs[item["phase_id"]]["phase-end"][1]["at"]) for item in attempts)
                and legacy_observed_versions(event_manifest(old, repo, event), anchor_manifest, names)
                == next(files for observed_at, files in reversed(snapshots) if observed_at <= at),
                f"Predecessor repair phase {terminal['phase_id']} crosses unrelated lifecycle work")
    return uncharged, (slice_id, final_index)


def collect_predecessor_scopes(draft, new_path, policy_value, lineage_cache, diagnostics, budget_results,
                               direct_only):
    """Gather declared and audited predecessor scopes under their inherited read policies."""
    groups = {}
    replaced = set()
    previous = draft
    inherited = read_policy(draft)
    while previous.get("setup_replacement") is not None:
        link = previous["setup_replacement"]
        source = absolute_file(link.get("contract_path"), {"_read_policy": inherited})
        identity = guarded_resolve(source, {"_read_policy": inherited})
        require(identity not in replaced, "Setup replacement cycle")
        replaced.add(identity)
        previous = with_read_policy(guarded_load(source, {"_read_policy": inherited}), inherited)
        inherited = read_policy(previous)

    def add(source, repo, work_item, contract_hash, state_path, state_hash, history_hash, slice_id, source_policy=None):
        source_policy = source_policy or policy_value
        source = absolute_file(source, source_policy)
        policies = read_policy(source_policy)
        source = state.guard_excluded_paths(source.absolute(), policies, pinned=bool(policies))
        if not policies:
            source = source.resolve()
        state_file = state.guard_excluded_paths(Path(state_path).absolute(), policies, pinned=bool(policies))
        if not policies:
            state_file = state_file.resolve()
        scope = {"slice_id": slice_id, "state_path": str(state_file), "state_sha256": state_hash,
                 "history_sha256": history_hash}
        key = (source, repo, work_item, contract_hash)
        group = groups.setdefault(key, {"scopes": [], "policies": []})
        group["policies"].extend(policies)
        existing = group["scopes"]
        duplicate = next((entry for entry in existing if entry["slice_id"] == slice_id), None)
        require(duplicate is None or duplicate == scope, "Conflicting predecessor scope snapshots")
        if duplicate is None:
            existing.append(scope)

    for item in draft.get("budget_continuity", []):
        repo = item["repo"]
        if "recovery_sources" in item:
            references = [(source["contract_path"], source["contract_sha256"], source["state_path"],
                           source["state_sha256"], source["history_sha256"], None)
                          for source in item["recovery_sources"]]
        else:
            references = [(item["source_contract_path"], item["source_contract_sha256"], item["source_state_path"],
                           item["source_state_sha256"], item.get("source_history_sha256"), item.get("source_slice_id"))]
        for raw, contract_hash, state_path, state_hash, history_hash, slice_id in references:
            add(raw, repo, item["work_item"], contract_hash, state_path, state_hash, history_hash, slice_id)
    for repo in ([] if direct_only else draft["repos"]):
        lineage = GateFixLineage(draft, repo, lineage_cache, allow_invalid_telemetry=diagnostics is not None)
        budget_continuity(draft, repo, new_path, gate_lineage=lineage)
        if budget_results is not None:
            budget_results.setdefault(repo, {})["gate_fix_budget"] = lineage.summary(0)
        for (source, cached_repo, inherited_policy), (audited, _, _, _) in lineage.cache.items():
            if cached_repo == repo:
                if budget_results is not None:
                    budget_results[repo].setdefault("repo_histories", []).append({
                        "contract_path": str(source), "state_path": audited["state_path"],
                        "review_fix_count": audited["review_fix_count"],
                        "review_fix_limit": audited["review_fix_limit"]})
                source_policy = {"_read_policy": inherited_policy}
                add(source, repo, draft["budget_work_items"][repo], guarded_sha(source, source_policy),
                    audited["state_path"], audited["state_sha256"], audited["history_sha256"], None, source_policy)
        for item in draft.get("budget_continuity", []):
            if item.get("repo") != repo or item.get("slice_id") is None:
                continue
            current = item
            inherited = read_policy(policy_value)
            while current:
                source = absolute_file(current["source_contract_path"], {"_read_policy": inherited})
                source_value = with_read_policy(guarded_load(source, {"_read_policy": inherited}), inherited)
                inherited = read_policy(source_value)
                slice_id = current["source_slice_id"]
                audited = audit_slice_history(source, repo, slice_id, inherited_policy=inherited, strict=True)
                if budget_results is not None:
                    budget_results.setdefault(repo, {}).setdefault("slice_histories", []).append({
                        "contract_path": str(source), "slice_id": slice_id,
                        "state_path": audited["state_path"], "review_fix_count": audited["review_fix_count"],
                        "review_fix_limit": audited["review_fix_limit"],
                        "historical_used_passes": audited["historical_used_passes"]})
                add(source, repo, item["work_item"], guarded_sha(source, source_value), audited["state_path"],
                    audited["state_sha256"], audited["history_sha256"], slice_id, source_value)
                current = next((entry for entry in source_value.get("budget_continuity", [])
                                if entry.get("repo") == repo and entry.get("slice_id") == slice_id), None)
    return groups, replaced


def collect_predecessor_telemetry(source, old, repo, checked_inputs, checked_dirs, diagnostics):
    return predecessor_telemetry.collect_predecessor_telemetry(
        source, old, repo, checked_inputs, checked_dirs, diagnostics,
        read_bytes=guarded_bytes, read_sha=guarded_sha, list_names=guarded_names,
        require=require, version=VERSION, slicer_prefix=slicer.PREFIX)


def reserve_predecessors(draft, new_path, successor_hash, policy_value, *, lineage_cache=None,
                         diagnostics=None, checked_inputs=None, budget_results=None, audit_only=False,
                         direct_only=False, checked_dirs=None):
    draft = with_read_policy(draft, read_policy(policy_value))
    require(not direct_only or audit_only, "Direct predecessor inspection is diagnostic only")
    if lineage_cache is None:
        lineage_cache = {}
    if checked_inputs is None:
        checked_inputs = {}
    groups, replaced = collect_predecessor_scopes(draft, new_path, policy_value, lineage_cache, diagnostics,
                                                  budget_results, direct_only)
    prepared = []
    approvals = {}
    def load_legacy_approvals(value, references):
        for reference in references:
            try:
                approvals.update(legacy_repair_evidence(value, [reference], checked_inputs))
            except (ValueError, OSError, KeyError, TypeError) as error:
                if diagnostics is None:
                    raise
                diagnostics.append({"check": "legacy_repair_recovery", "message": str(error)})

    load_legacy_approvals(draft, draft.get("legacy_repair_recovery", []))
    if not direct_only:
        for source, _, _, _ in groups:
            candidate = with_read_policy(guarded_load(source, draft), read_policy(draft))
            inherited = candidate.get("legacy_repair_recovery")
            if inherited:
                require(candidate.get("setup_replacement") is not None, "Legacy repair approval needs a published replacement")
                replacement_chain(candidate, source)
                load_legacy_approvals(candidate, inherited)
    used_approvals = set()
    for (source, repo, work_item, contract_hash), group in groups.items():
        scopes = group["scopes"]
        inherited = (*read_policy(policy_value), *group["policies"])
        old = with_read_policy(guarded_load(source, {"_read_policy": inherited}), inherited)
        if old.get("workflow") == "ship":
            slicer.validate_binding(state, source, old, read_policy(old), historical=True)
        if direct_only:
            require(guarded_sha(source, old) == contract_hash, "Predecessor contract seal mismatch")
            for scope in scopes:
                expected_dir = source.parent / repo
                if scope["slice_id"] is not None:
                    expected_dir = expected_dir / "slices" / state.relative_path(scope["slice_id"])
                state_path = absolute_file(scope["state_path"], old)
                require(guarded_resolve(state_path.parent, old) == guarded_resolve(expected_dir, old)
                        and guarded_sha(state_path, old) == scope["state_sha256"],
                        "Predecessor state seal mismatch")
        scope_states = {scope["slice_id"]: guarded_load(absolute_file(scope["state_path"], old), old) for scope in scopes}
        phases, phase_seals = collect_predecessor_telemetry(source, old, repo, checked_inputs, checked_dirs,
                                                            diagnostics)
        scope_histories = {}

        def histories(slice_id):
            if slice_id not in scope_histories:
                scope_directory = source.parent / repo
                if slice_id is not None:
                    scope_directory = scope_directory / "slices" / state.relative_path(slice_id)
                scope_histories[slice_id] = guarded_history(scope_directory, old)
            return scope_histories[slice_id]

        matched_repairs = set()
        recovered_repairs = set()
        recovered_phases = set()
        recovery_seals = {}
        for path, (digest, recovery, signers) in approvals.items():
            try:
                if recovery.get("repo") != repo or guarded_resolve(recovery.get("contract_path"), old) != source:
                    continue
                used_approvals.add(path)
                recovered, charged = reconcile_legacy_repair(
                    recovery, old, repo, source, contract_hash, scopes, phases, phase_seals, histories, signers,
                    checked_inputs)
                require(not recovered & recovered_phases and charged not in recovered_repairs,
                        "Legacy repairs reuse a phase or charged lifecycle event")
                recovered_phases.update(recovered)
                if charged is not None:
                    recovered_repairs.add(charged)
                recovery_seals[path] = digest
            except (ValueError, OSError, KeyError, TypeError, StopIteration) as error:
                if diagnostics is None:
                    raise
                diagnostics.append({"check": "legacy_repair_recovery", "path": path, "message": str(error)})

        phase_context = predecessor_phases.PredecessorPhaseContext(
            contract_hash=contract_hash,
            histories=histories,
            matched_repairs=matched_repairs,
            old=old,
            phase_seals=phase_seals,
            phases=phases,
            recovered_phases=recovered_phases,
            repo=repo,
            scope_states=scope_states,
            source=source)
        phase_access = predecessor_phases.PredecessorPhaseAccess(
            absolute_file=absolute_file,
            applied_findings=applied_findings,
            bound=bound,
            checked_slice_schedule=checked_slice_schedule,
            event_manifest=event_manifest,
            guarded_load=guarded_load,
            guarded_resolve=guarded_resolve,
            guarded_sha=guarded_sha,
            in_scope=in_scope,
            manifest=manifest,
            repo_read_excludes=repo_read_excludes,
            require=require,
            run_local_evidence_path=run_local_evidence_path,
            source_names=source_names,
            timestamp=timestamp,
            validate_repo_finding_freshness=validate_repo_finding_freshness,
            validate_repo_partial_retry=validate_repo_partial_retry,
            state=state, version=VERSION)
        phase_audit = predecessor_phases.PredecessorPhaseAudit(phase_context, phase_access)

        for phase_id, phase in phases.items():
            if diagnostics is None:
                phase_audit.audit(phase_id, phase)
                continue
            try:
                phase_audit.audit(phase_id, phase)
            except (ValueError, OSError, KeyError, TypeError) as error:
                issue = {"phase_id": phase_id, "message": str(error)}
                start = phase.get("phase-start", (None, {}))[1]
                end = phase.get("phase-end", (None, {}))[1]
                missing = []
                if start.get("phase") in {"review-fix", "gate-fix"}:
                    for label, boundary in (("start", start), ("end", end)):
                        if boundary and boundary.get("repair_source") is None:
                            missing.append(label + ".repair_source")
                    if (start.get("capsule_path") and end
                            and start.get("agent_id") == end.get("agent_id")):
                        missing.append("actual_repair_author")
                if missing:
                    if len(missing) >= 2 and end and end.get("status") != "passed":
                        missing.extend(("sealed_host_dispatch_and_result", "observed_file_versions_and_writes"))
                        if not end.get("checkpoint_sha256"):
                            missing.append("host_observation_seal")
                    issue["missing_bindings"] = missing
                diagnostics.append(issue)

        require(diagnostics is not None or recovered_repairs <= matched_repairs,
                "Legacy repair evidence lacks a validated charged lifecycle event")

        if (not histories(None)
                and draft.get("original_review_base", {}).get("repo") != repo):
            for scope in scopes:
                if scope["slice_id"] is None:
                    continue
                events = histories(scope["slice_id"])
                if not events:
                    continue
                initial = manifest(old, repo, events[0][2]["base_manifest"])
                latest = event_manifest(old, repo, events[-1][2])
                names = source_names(old, repo)
                changed = names.changed(initial, latest) & names.keys(events[-1][2].get("touched", []))
                if changed:
                    message = (f"Slice-only predecessor {old['run_id']}/{scope['slice_id']} "
                               "has changes requiring original_review_base")
                    if diagnostics is None:
                        raise ValueError(message)
                    diagnostics.append({"check": "slice_review_base", "slice_id": scope["slice_id"],
                                        "message": message})

        if audit_only:
            continue
        reservation = {"schema_version": VERSION, "source_contract_path": str(source),
                       "source_contract_sha256": contract_hash, "repo": repo, "work_item": work_item,
                       "successor_contract_path": str(guarded_resolve(new_path, policy_value)), "successor_contract_sha256": successor_hash,
                       "scopes": sorted(scopes, key=lambda scope: scope["slice_id"] or ""), "telemetry": phase_seals}
        if recovery_seals:
            reservation["legacy_repair_recovery"] = recovery_seals
        target = state.guard_excluded_paths((source.parent / repo / "successor-reservation.json").absolute(),
                                            read_policy(old), pinned=bool(read_policy(old)))
        payload = json_bytes(reservation)
        if checked_inputs is not None:
            checked_inputs[str(target)] = (guarded_sha(target, old) if guarded_exists(target, old) else None)
        if guarded_exists(target, old):
            existing = guarded_load(target, old)
            if guarded_bytes(target, old) != payload:
                earlier = absolute_file(existing.get("successor_contract_path"), old)
                earlier_identity = guarded_resolve(earlier, old)
                require(earlier_identity in replaced or
                        any(path == earlier_identity and source_repo == repo
                            and source_work == work_item and digest == existing.get("successor_contract_sha256")
                            for path, source_repo, source_work, digest in groups),
                        "Predecessor already reserved for a different successor")
                require(existing.get("schema_version") == VERSION
                        and guarded_resolve(existing.get("source_contract_path"), old) == source
                        and guarded_sha(earlier, old) == existing.get("successor_contract_sha256")
                        and existing.get("source_contract_sha256") == contract_hash and existing.get("repo") == repo
                        and existing.get("work_item") == work_item
                        and existing.get("telemetry") == reservation["telemetry"]
                        and existing.get("legacy_repair_recovery", {}) == recovery_seals
                        and isinstance(existing.get("scopes"), list)
                        and all(scope in reservation["scopes"] for scope in existing["scopes"]),
                        "Historical predecessor reservation mismatch")
        else:
            with state.open_directory(guarded_resolve(target.parent, old)):
                pass
            prepared.append((target, payload, old))
    for path in approvals.keys() - used_approvals:
        message = f"Legacy repair evidence does not bind an audited predecessor: {path}"
        if diagnostics is None:
            raise ValueError(message)
        diagnostics.append({"check": "legacy_repair_recovery", "message": message})
    return prepared


def replace_setup(contract_path, draft_path, reason, *, bootstrap_policy, check=False, expected_check=None,
                  policy_sha256=None, policy_path=None, excluded_related_runs=(), legacy_recovery=()):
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


def scope_amendment(contract_path, value, repo, path, events, initial):
    """Validate a bounded, run-local addition without replacing the sealed schedule."""
    path = absolute_file(path, value)
    run = Path(contract_path).parent.resolve()
    require(path.resolve().is_relative_to(run), "Scope amendment must be run-local")
    amendment = state.load(path)
    bound(value, repo, amendment)
    require(amendment.get("approved_by") == "user", "Scope amendment requires user approval")
    state.text(amendment.get("user_authorization"), "scope amendment authorization")
    state.text(amendment.get("reason"), "scope amendment reason")
    require(amendment.get("contract_sha256") == sha(contract_path), "Scope amendment contract changed")
    declaration = value.get("slice_schedules", {}).get(repo, {})
    require(amendment.get("schedule_sha256") == declaration.get("sha256"), "Scope amendment schedule changed")
    schedule, _ = checked_slice_schedule(value, repo, declaration.get("path"))
    slices = schedule["slices"]
    anchor_path = absolute_file(amendment.get("previous_state_path"), value)
    require(anchor_path.resolve().is_relative_to(run), "Scope amendment state must be run-local")
    require(amendment.get("previous_state_sha256") == sha(anchor_path), "Scope amendment state changed")
    matches = [(i, event) for i, (_, event_path, event) in enumerate(events) if event_path == anchor_path]
    require(len(matches) == 1, "Scope amendment must reference repo history")
    index, anchor = matches[0]
    require(anchor.get("status") == "reviewed", "Scope amendment needs reviewed source")
    require(amendment.get("author_agent_id") == anchor.get("current_author_agent_id"), "Scope amendment author differs")
    require(timestamp(anchor["at"]) <= timestamp(amendment.get("approved_at")) <= datetime.now(timezone.utc),
            "Invalid scope amendment time")
    require(all(event.get("scope_amendment_path") == str(path) for _, _, event in events[index + 1:]),
            "Scope amendment is not linked through subsequent history")
    before_path = absolute_file(amendment.get("before_manifest"), value)
    require(str(before_path) == anchor.get("source_manifest") and
            amendment.get("before_manifest_sha256") == sha(before_path), "Scope amendment source changed")
    before = manifest(value, repo, before_path)
    require(before["fingerprint"] == anchor["source_fingerprint"] and before["head"] == initial["head"],
            "Scope amendment source is not the reviewed source")
    original_gate = state.load(absolute_file(anchor.get("slice_gate_path"), value))
    bound(value, repo, original_gate)
    check_seals(original_gate["artifact_hashes"], value)
    require(amendment.get("slice_states") == original_gate.get("slices"),
            "Scope amendment must bind all accepted slices")
    for identifier, expected_hash in amendment["slice_states"].items():
        state.relative_path(identifier)
        slice_events = history(run / repo / "slices" / identifier, value)
        require(slice_events and slice_events[-1][2].get("status") == "accepted" and
                sha(slice_events[-1][1]) == expected_hash, "Scope amendment accepted slices changed")
    additions = amendment.get("paths")
    require(isinstance(additions, list) and additions and len(additions) == len(set(additions)),
            "Scope amendment needs unique paths")
    root = Path(value["repo_paths"][repo])
    names = source_names(value, repo)
    baseline_guard = lambda p: guard_path(p, value)
    for name in anchor.get("scope", []) + anchor.get("source_scope", []):
        guard_path(root / state.relative_path(name), value, scope=True)
    for name in additions:
        state.relative_path(name)
        require(not any(char in name for char in "*?[]"), "Scope amendment paths cannot be patterns")
        guard_path(root / name, value, scope=True)
    policies = read_policy(value)
    tracked = state.scoped_tracked_paths(
        root, additions, names.read_excludes,
        guard=(lambda path: state.guard_excluded_paths(path, policies, pinned=True)) if policies else None)
    require(len(names.keys(additions)) == len(additions), "Scope amendment needs unique source entries")
    before_files, initial_files = names.files(before["files"]), names.files(initial["files"])
    already_scoped = names.keys(anchor.get("scope", []) + anchor.get("source_scope", []))
    baseline_dir = guard_path(anchor["baseline_dir"], value)
    for name in additions:
        require(name in tracked, "Scope amendment path must be tracked")
        key = names.key(name)
        require(not any(in_scope(spelling, item["write_scope"], names)
                        for item in slices for spelling in {name, key}),
                "Scope amendment path belongs to an approved slice")
        require(key not in already_scoped,
                "Scope amendment path is already scoped")
        require(before_files.get(key, state.MISSING) == initial_files.get(key, state.MISSING),
                "Scope amendment cannot adopt pre-existing source drift")
        try:
            record = state.baseline_record(root, baseline_dir, name, guard=baseline_guard)
        except ValueError as error:
            raise ValueError("Scope amendment needs a matching first-touch baseline") from error
        require(record is not None and record.get("state") == initial_files.get(key) and
                state.file_state(state.safe_path(baseline_dir, record["path"], guard=baseline_guard)) == record["state"],
                "Scope amendment needs a matching first-touch baseline")
    return additions, [str(path), str(anchor_path), str(before_path), anchor["slice_gate_path"]]


def requirement_amendment(value, contract_path, path, previous_path):
    """Validate one explicit, run-local user amendment against its pre-cutover state."""
    root = Path(contract_path).parent.resolve()
    path = absolute_file(path, value)
    require(path.resolve().is_relative_to(root), "Amendment must be run-local")
    a = state.load(path)
    require(isinstance(a, dict) and a.get("schema_version") == VERSION
            and a.get("run_id") == value["run_id"] and a.get("workflow") == "ship",
            "Amendment belongs to a different run")
    require(value["workflow"] == "ship" and value["repos"] == [a.get("repo")],
            "Amendment supports exactly one included ship repo")
    require(a.get("contract_sha256") == sha(contract_path)
            and a.get("approved_snapshot_sha256") == value["plan_sha256"],
            "Amendment contract or snapshot mismatch")
    require(a.get("previous_state_path") == str(previous_path)
            and a.get("previous_state_sha256") == sha(previous_path), "Amendment state binding mismatch")
    require(a.get("approved_by") == "user", "Amendment needs user approval")
    for key in ("user_question", "user_answer", "reason"):
        state.text(a.get(key), "amendment " + key)
    require(timestamp(state.load(previous_path)["at"]) <= timestamp(a.get("approved_at"))
            <= datetime.now(timezone.utc), "Invalid amendment time")
    changes = a.get("changes")
    require(isinstance(changes, list) and len(changes) == 1, "Amendment must name exactly one criterion")
    change = changes[0]
    base_fields = {"criterion_id", "old_requirement", "old_verification", "new_requirement", "new_verification"}
    environment_fields = {"old_environment", "new_environment"}
    scope_fields = {"old_data_scope", "new_data_scope"}
    allowed_fields = {frozenset(base_fields), frozenset(base_fields | environment_fields),
                      frozenset(base_fields | scope_fields), frozenset(base_fields | environment_fields | scope_fields)}
    require(isinstance(change, dict) and frozenset(change) in allowed_fields, "Invalid amendment change")
    items = [c for c in value["criteria"] if c["id"] == change["criterion_id"] and a["repo"] in c["repos"]]
    require(len(items) == 1 and items[0]["requirement"] == change["old_requirement"]
            and items[0]["verification"] == change["old_verification"], "Amendment original criterion mismatch")
    state.text(change["new_requirement"], "amended requirement")
    state.text(change["new_verification"], "amended verification")
    if environment_fields <= set(change):
        require(items[0]["environment"] == change["old_environment"], "Amendment original environment mismatch")
        state.text(change["new_environment"], "amended environment")
    if scope_fields <= set(change):
        require(items[0]["data_scope"] == change["old_data_scope"], "Amendment original data_scope mismatch")
        state.text(change["new_data_scope"], "amended data_scope")
    require((change["new_requirement"], change["new_verification"]) !=
            (change["old_requirement"], change["old_verification"]), "Empty amendment")
    return a


def validate_fix_amendment_criteria(value, criteria):
    return contract_rules.validate_fix_amendment_criteria(value, criteria, state=state, unique_ids=unique_ids)


def validate_fix_amendment_request(contract_path, value, approval, previous_sha256):
    """Check an approval against the current contract and every repository history."""
    require(value["workflow"] == "fix", "Requirement additions require a fix run")
    require(isinstance(approval, dict) and approval.get("schema_version") == VERSION
            and approval.get("run_id") == value["run_id"] and approval.get("workflow") == "fix",
            "Amendment belongs to a different run")
    require(approval.get("contract_sha256") == guarded_sha(contract_path, value),
            "Amendment contract changed")
    require("previous_amendment_sha256" in approval
            and approval["previous_amendment_sha256"] == previous_sha256,
            "Amendment predecessor changed")
    require(approval.get("approved_by") == "user" and approval.get("decision") == "approve",
            "Amendment needs user approval")
    for field in ("user_question", "user_answer", "reason"):
        state.text(approval.get(field), "amendment " + field)
    approved_at = timestamp(approval.get("approved_at"))
    require(approved_at <= datetime.now(timezone.utc), "Invalid amendment time")
    anchors = approval.get("previous_states")
    require(isinstance(anchors, dict) and set(anchors) == set(value["repos"]),
            "Amendment must bind every repository")
    validate_fix_amendment_criteria(value, approval.get("criteria"))
    root = Path(contract_path).parent
    require(not guarded_exists(root / "completion.json", value), "Completed run cannot be amended")
    require_unreserved(value, contract_path)
    telemetry = guard_path(root / "telemetry", value)
    if guarded_exists(telemetry, value):
        for name in guarded_names(telemetry, value):
            if not name.endswith("-start.json"):
                continue
            start_path = guard_path(telemetry / name, value)
            start = guarded_load(start_path, value)
            end_path = guard_path(telemetry / (name[:-len("-start.json")] + "-end.json"), value)
            require(guarded_exists(end_path, value), "Amendment blocked by an open phase")
            end = guarded_load(end_path, value)
            require(start.get("event") == "phase-start" and end.get("event") == "phase-end"
                    and start.get("phase_id") == end.get("phase_id")
                    and start.get("run_id") == end.get("run_id") == value["run_id"]
                    and start.get("repo") == end.get("repo")
                    and start.get("phase") == end.get("phase")
                    and timestamp(start.get("at")) <= timestamp(end.get("at")),
                    "Amendment blocked by an invalid phase")
    for repo in value["repos"]:
        anchor = anchors[repo]
        require(isinstance(anchor, dict), "Invalid amendment state binding")
        audit = validate_history(contract_path, repo)
        require(anchor.get("path") == audit["state_path"] and anchor.get("sha256") == audit["state_sha256"]
                and anchor.get("history_sha256") == audit["history_sha256"],
                "Amendment repository history changed")
        current = guarded_load(audit["state_path"], value)
        require(timestamp(current["at"]) <= approved_at, "Amendment predates repository state")
        fresh(value, repo, current["source_manifest"],
              sorted(set(current["scope"]) | set(current["source_scope"])), current["excludes"])


def fix_amendment_records(contract_path, value):
    """Read registered fix additions from the coordinator's immutable history."""
    if value["workflow"] != "fix":
        return []
    root = Path(contract_path).parent
    coordinator = value["repos"][0]
    events = history(root / coordinator, value)
    effective = copy.deepcopy(value)
    records = []
    previous_hash = None
    for index, (_, path, event) in enumerate(events):
        if event.get("fix_requirement_amendment_applied") is not True:
            continue
        require(index > 0, "Amendment registration must follow initialization")
        previous_path, previous = events[index - 1][1:]
        transient = {"at", "sequence", "artifact_hashes", "fix_requirement_amendment_path",
                     "fix_requirement_amendment_sha256", "fix_requirement_amendment_applied",
                     "budget_grant", "budget_grant_applied", "deferral_applied", "amendment_applied",
                     "gate_correction_reason"}
        require({k: v for k, v in event.items() if k not in transient}
                == {k: v for k, v in previous.items() if k not in transient},
                "Amendment registration changed lifecycle context")
        amendment_path = run_local_evidence_path(event.get("fix_requirement_amendment_path"), root,
                                                 value, "Requirement amendment")
        amendment_hash = guarded_sha(amendment_path, value)
        require(event.get("fix_requirement_amendment_sha256") == amendment_hash
                and event.get("artifact_hashes", {}).get(str(amendment_path)) == amendment_hash,
                "Amendment registration seal mismatch")
        approval = guarded_load(amendment_path, value)
        require(isinstance(approval, dict) and approval.get("schema_version") == VERSION
                and approval.get("run_id") == value["run_id"] and approval.get("workflow") == "fix"
                and approval.get("contract_sha256") == guarded_sha(contract_path, value)
                and "previous_amendment_sha256" in approval
                and approval["previous_amendment_sha256"] == previous_hash,
                "Invalid amendment identity or chain")
        require(approval.get("approved_by") == "user" and approval.get("decision") == "approve",
                "Amendment needs user approval")
        for field in ("user_question", "user_answer", "reason"):
            state.text(approval.get(field), "amendment " + field)
        approved_at = timestamp(approval.get("approved_at"))
        require(approved_at <= timestamp(event["at"]), "Amendment approved after registration")
        anchor_sequences = {}
        anchors = approval.get("previous_states")
        require(isinstance(anchors, dict) and set(anchors) == set(value["repos"]),
                "Amendment must bind every repository")
        for repo, anchor in anchors.items():
            require(isinstance(anchor, dict), "Invalid amendment state binding")
            candidates = history(root / repo, value)
            matches = [(state_path, record) for _, state_path, record in candidates
                       if str(state_path) == anchor.get("path")]
            require(len(matches) == 1 and guarded_sha(matches[0][0], value) == anchor.get("sha256")
                    and event.get("artifact_hashes", {}).get(str(matches[0][0])) == anchor["sha256"]
                    and timestamp(matches[0][1]["at"]) <= approved_at,
                    "Amendment state binding changed")
            for _, state_path, _ in candidates:
                require(event.get("artifact_hashes", {}).get(str(state_path)) == guarded_sha(state_path, value),
                        "Amendment history prefix changed")
                if state_path == matches[0][0]:
                    break
            anchor_sequences[repo] = next(seq for seq, state_path, _ in candidates if state_path == matches[0][0])
            if repo == coordinator:
                require(matches[0][0] == previous_path, "Amendment coordinator state changed")
            state.text(anchor.get("history_sha256"), "amendment history hash")
        validate_fix_amendment_criteria(effective, approval.get("criteria"))
        effective["criteria"].extend(copy.deepcopy(approval["criteria"]))
        records.append({"path": str(amendment_path), "sha256": amendment_hash,
                        "state_path": str(path), "at": event["at"], "anchor_sequences": anchor_sequences,
                        "criteria": copy.deepcopy(approval["criteria"])})
        previous_hash = amendment_hash
    return records


def register_fix_amendment(contract_path, approval):
    """Publish a user-approved addition and its coordinator history event under the run lock."""
    approval = copy.deepcopy(approval)
    value = contract(contract_path)
    registrations = value.get("_fix_amendments", [])
    if registrations and guarded_load(registrations[-1]["path"], value) == approval:
        latest = registrations[-1]
        return {key: latest[key] for key in ("path", "sha256", "state_path")}
    previous_hash = registrations[-1]["sha256"] if registrations else None
    validate_fix_amendment_request(contract_path, value, approval, previous_hash)
    root = Path(contract_path).parent
    coordinator = value["repos"][0]
    events = history(root / coordinator, value)
    previous_path, previous = events[-1][1:]
    sequence = len(registrations) + 1
    directory = root / "requirement-amendments"
    payload = (json.dumps(approval, indent=2, ensure_ascii=True) + "\n").encode()
    expected_hash = hashlib.sha256(payload).hexdigest()
    output = directory / f"{sequence}-{expected_hash}.json"
    require_writable_run(output, contract_path, value)
    if guarded_exists(output, value):
        require(guarded_load(output, value) == approval, "Unpublished amendment input differs")
    else:
        state.write_once(output, approval, pinned=bool(read_policy(value)))
    amendment_hash = guarded_sha(output, value)
    require(amendment_hash == expected_hash, "Amendment changed during registration")
    validate_fix_amendment_request(contract_path, value, approval, previous_hash)
    seals = dict(previous.get("artifact_hashes", {}))
    for repo in value["repos"]:
        anchor = approval["previous_states"][repo]
        for _, state_path, _ in history(root / repo, value):
            seals[str(state_path)] = guarded_sha(state_path, value)
            if str(state_path) == anchor["path"]:
                break
    seals[str(output)] = amendment_hash
    event = {**previous, "sequence": len(events) + 1, "at": datetime.now(timezone.utc).isoformat(),
             "fix_requirement_amendment_path": str(output),
             "fix_requirement_amendment_sha256": amendment_hash,
             "fix_requirement_amendment_applied": True, "artifact_hashes": seals}
    for field in ("budget_grant", "budget_grant_applied", "deferral_applied", "amendment_applied",
                  "gate_correction_reason"):
        event.pop(field, None)
    state.write_once(root / coordinator / f"state-{len(events) + 1}.json", event,
                     pinned=bool(read_policy(value)))
    return {"path": str(output), "sha256": amendment_hash,
            "state_path": str(root / coordinator / f"state-{len(events) + 1}.json")}


def requirement_amendment_suffix(value, criterion_id):
    """Amendment hashes at least as new as the last amendment that touched the criterion."""
    amendments = value.get("_amendments") or []
    touches = [i for i, applied in enumerate(amendments) if applied["criterion_id"] == criterion_id]
    return {amendments[touches[-1]]["sha256"]} if touches else set()


def amended_dependency_bindings(value, repo, record, criterion, *, historical=False):
    """Check all participating repositories against their current full lifecycle scope."""
    dependencies = set(criterion["repos"]) - {repo}
    manifests = record.get("dependency_manifests", {})
    bindings = record.get("dependency_state_bindings", {})
    require(isinstance(manifests, dict) and dependencies <= set(manifests),
            "Missing cross-repo source binding")
    require(isinstance(bindings, dict) and set(bindings) == dependencies,
            "Missing cross-repo state bindings")
    paths = []
    root = Path(value["_contract_path"]).parent
    for dependency in sorted(dependencies):
        events = history(root / dependency, value)
        require(events, f"Missing dependency history: {dependency}")
        binding = bindings[dependency]
        require(isinstance(binding, dict), "Invalid cross-repo state binding")
        matches = [(path, event) for _, path, event in events if str(path) == binding.get("state_path")]
        require(len(matches) == 1 and guarded_sha(matches[0][0], value) == binding.get("state_sha256"),
                "Cross-repo state changed")
        state_path, observed = matches[0]
        if not historical:
            require(state_path == events[-1][1], "Cross-repo state is stale")
        scope = sorted(set(observed.get("scope", [])) | set(observed.get("source_scope", [])))
        require(scope, f"Missing dependency source scope: {dependency}")
        dependency_path = absolute_file(manifests[dependency], value)
        require(guarded_sha(dependency_path, value) == binding.get("manifest_sha256"),
                "Cross-repo manifest changed")
        final = manifest(value, dependency, dependency_path)
        state.match_source(final, event_manifest(value, dependency, observed), repo_read_excludes(value, dependency))
        if not historical:
            fresh(value, dependency, dependency_path, scope, observed.get("excludes", []))
        paths.extend([str(dependency_path), str(state_path)])
    return paths


def bind_amended_dependencies(value, repo, record, criterion):
    """Bind recorded dependency manifests to the current immutable repository states."""
    require("dependency_state_bindings" not in record, "Dependency state bindings are generated by the helper")
    manifests = record.get("dependency_manifests", {})
    dependencies = set(criterion["repos"]) - {repo}
    require(isinstance(manifests, dict) and dependencies <= set(manifests), "Missing cross-repo source binding")
    root = Path(value["_contract_path"]).parent
    bindings = {}
    for dependency in sorted(dependencies):
        events = history(root / dependency, value)
        require(events, f"Missing dependency history: {dependency}")
        state_path = events[-1][1]
        manifest_path = absolute_file(manifests[dependency], value)
        bindings[dependency] = {"state_path": str(state_path), "state_sha256": guarded_sha(state_path, value),
                                "manifest_sha256": guarded_sha(manifest_path, value)}
    record["dependency_state_bindings"] = bindings
    return amended_dependency_bindings(value, repo, record, criterion)


def amended_execution_binding(value, repo, record, criterion, *, historical=False):
    """Validate an added empirical requirement against the runner's sealed phase and result."""
    require(criterion["kind"] == "empirical", "Added static requirement needs checker inspection")
    root = Path(value["_contract_path"]).parent
    path = run_local_evidence_path(record.get("amended_execution_path"), root, value, "Requirement execution")
    execution = guarded_load(path, value)
    bound(value, repo, execution)
    require(execution.get("criterion_id") == criterion["id"], "Wrong requirement execution")
    matching = [item for item in value["_fix_amendments"] if criterion["id"] in
                {entry["id"] for entry in item["criteria"]}]
    require(len(matching) == 1 and execution.get("amendment_sha256") == matching[0]["sha256"]
            and record.get("amendment_sha256") == matching[0]["sha256"], "Wrong requirement amendment binding")
    for field in ("command", "exit_code", "before_manifest", "after_manifest", "dependency_manifests",
                  "dependency_state_bindings"):
        require(record.get(field) == execution.get(field), "Requirement execution differs: " + field)
    require(execution.get("artifact_paths") == record.get("artifact_paths"),
            "Requirement execution artifacts differ")
    start_path = run_local_evidence_path(execution.get("phase_start_path"), root, value, "Requirement phase")
    start = guarded_load(start_path, value)
    phase_id = start.get("phase_id")
    require(isinstance(phase_id, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", phase_id)
            and start_path.resolve() == (root / "telemetry" / f"{phase_id}-start.json").resolve(),
            "Invalid requirement phase")
    end_path = absolute_file(root / "telemetry" / f"{phase_id}-end.json", value)
    end = guarded_load(end_path, value)
    require(start.get("event") == "phase-start" and end.get("event") == "phase-end"
            and start.get("phase") == end.get("phase") == "requirement-check"
            and start.get("repo") == end.get("repo") == repo
            and start.get("run_id") == end.get("run_id") == value["run_id"]
            and matching[0]["sha256"] in start.get("fix_amendment_sha256s", [])
            and execution.get("phase_start_sha256") == guarded_sha(start_path, value)
            and end.get("start_sha256") == guarded_sha(start_path, value)
            and end.get("checkpoint_path") == str(path)
            and end.get("checkpoint_sha256") == guarded_sha(path, value)
            and end.get("status") == ("passed" if execution.get("exit_code") == 0 else "failed"),
            "Requirement execution phase is not bound to its result")
    snapshot = start.get("fix_checker_state")
    require(isinstance(snapshot, dict), "Requirement phase lacks a source binding")
    snapshot_path = run_local_evidence_path(snapshot.get("path"), root, value, "Requirement source state")
    require(snapshot_path.parent.resolve() == (root / repo).resolve()
            and guarded_sha(snapshot_path, value) == snapshot.get("sha256")
            and any(path.resolve() == snapshot_path.resolve() for _, path, _ in history(root / repo, value)),
            "Requirement source state changed")
    source = event_manifest(value, repo, guarded_load(snapshot_path, value))
    require(source["fingerprint"] == snapshot.get("source_fingerprint"), "Requirement source fingerprint changed")
    for field in ("before_manifest", "after_manifest"):
        state.match_source(manifest(value, repo, execution[field]), source, repo_read_excludes(value, repo))
    require(timestamp(start["at"]) >= timestamp(matching[0]["at"])
            and timestamp(end["at"]) >= timestamp(start["at"]), "Requirement phase predates amendment")
    hashes = execution.get("artifact_hashes")
    expected = {execution["before_manifest"], execution["after_manifest"], *execution["artifact_paths"],
                *execution.get("dependency_manifests", {}).values()}
    require(isinstance(hashes, dict) and set(hashes) == expected, "Requirement execution artifacts are incomplete")
    check_seals(hashes, value)
    dependencies = amended_dependency_bindings(value, repo, record, criterion, historical=historical)
    return [str(path), str(start_path), str(end_path), matching[0]["path"], matching[0]["state_path"], *dependencies]


def amended_static_binding(value, repo, record, criterion, *, historical=False):
    """Bind a static added requirement to the independent checker's returned inspection."""
    require(criterion["kind"] == "static" and record.get("producer") == "checker",
            "Added static requirement needs checker inspection")
    root = Path(value["_contract_path"]).parent
    path = run_local_evidence_path(record.get("checker_inspection_path"), root, value, "Checker inspection")
    inspection = guarded_load(path, value)
    bound(value, repo, inspection)
    for field in ("claims", "kind", "producer", "status", "assertion", "environment", "data_scope",
                  "before_manifest", "after_manifest", "artifact_paths", "dependency_manifests", "amendment_sha256"):
        require(record.get(field) == inspection.get(field), "Checker inspection differs: " + field)
    state.text(inspection.get("assertion"), "checker assertion")
    sites = inspection.get("sites")
    require(isinstance(sites, list) and sites and all(isinstance(site, str) and site.strip() for site in sites),
            "Checker inspection needs observed sites")
    matching = [item for item in value["_fix_amendments"] if criterion["id"] in
                {entry["id"] for entry in item["criteria"]}]
    require(len(matching) == 1 and inspection.get("amendment_sha256") == matching[0]["sha256"],
            "Wrong requirement amendment binding")
    phase_id = inspection.get("checker_phase_id")
    require(isinstance(phase_id, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", phase_id), "Invalid checker phase ID")
    start_path = absolute_file(root / "telemetry" / f"{phase_id}-start.json", value)
    end_path = absolute_file(root / "telemetry" / f"{phase_id}-end.json", value)
    start, end = guarded_load(start_path, value), guarded_load(end_path, value)
    require(start.get("phase") == end.get("phase") == "checker"
            and start.get("event") == "phase-start" and end.get("event") == "phase-end"
            and start.get("repo") == end.get("repo") == repo
            and start.get("run_id") == end.get("run_id") == value["run_id"]
            and matching[0]["sha256"] in start.get("fix_amendment_sha256s", [])
            and end.get("start_sha256") == guarded_sha(start_path, value)
            and end.get("checkpoint_path") == str(path) and end.get("checkpoint_sha256") == guarded_sha(path, value)
            and end.get("status") == "passed" and isinstance(end.get("agent_id"), str) and end["agent_id"].strip(),
            "Checker phase does not bind the inspection")
    require_independent_checker(value, end["agent_id"])
    require(timestamp(start["at"]) >= timestamp(matching[0]["at"])
            and timestamp(end["at"]) >= timestamp(start["at"]), "Checker phase predates amendment")
    snapshot = start.get("fix_checker_state")
    require(isinstance(snapshot, dict), "Checker phase lacks a source binding")
    snapshot_path = run_local_evidence_path(snapshot.get("path"), root, value, "Checker source state")
    require(snapshot_path.parent.resolve() == (root / repo).resolve()
            and guarded_sha(snapshot_path, value) == snapshot.get("sha256")
            and any(candidate.resolve() == snapshot_path.resolve() for _, candidate, _ in history(root / repo, value)),
            "Checker source state changed")
    source = event_manifest(value, repo, guarded_load(snapshot_path, value))
    require(source["fingerprint"] == snapshot.get("source_fingerprint"), "Checker source fingerprint changed")
    for field in ("before_manifest", "after_manifest"):
        state.match_source(manifest(value, repo, record[field]), source, repo_read_excludes(value, repo))
    dependencies = amended_dependency_bindings(value, repo, record, criterion, historical=historical)
    return [str(path), str(start_path), str(end_path), str(snapshot_path), matching[0]["path"],
            matching[0]["state_path"], *dependencies]


def require_independent_checker(value, agent_id):
    """Reject a checker who authored repository or slice implementation in this run."""
    state.text(agent_id, "checker agent ID")
    root = Path(value["_contract_path"]).parent
    authors = set()
    for repo in value["repos"]:
        directory = root / repo
        histories = [directory]
        slices = directory / "slices"
        if guarded_exists(slices, value):
            histories.extend(slices / name for name in guarded_names(slices, value)
                             if guard_path(slices / name, value).is_dir())
        for item in histories:
            for _, _, event in history(item, value):
                for field in ("original_agent_id", "current_author_agent_id", "author_agent_id"):
                    if event.get(field):
                        authors.add(event[field])
                slice_authors = event.get("slice_authors", {})
                if isinstance(slice_authors, dict):
                    authors.update(author for author in slice_authors.values() if isinstance(author, str))
    require(agent_id not in authors, "Checker must be independent of every implementation author")


def continuity_declarations(value, *, historical=False):
    return continuity_service().continuity_declarations(value, historical=historical)


def contract(path, *, draft=None, pending_replacement=None, inherited_policy=(), excluded_related_runs=(),
             related_inputs=None, lineage_cache=None, slicer_draft=False):
    path = absolute_file(path) if draft is None else Path(path).absolute()
    value = state.load(path) if draft is None else copy.deepcopy(draft)
    require(isinstance(value, dict), "Contract must be an object")
    require("slicer_draft" not in value or (slicer_draft and draft is not None and value["slicer_draft"] is True),
            "Slicer draft is not a lifecycle contract")
    require(not {"_amendment", "_fix_amendments", "_contract_path", "_read_policy", "_setup_replacements", "_pending_replacement"} & value.keys(),
            "Contract cannot define internal state")
    if inherited_policy:
        value = with_read_policy(value, inherited_policy)
    require(value.get("schema_version") == VERSION, "Expected workflow contract v2")
    require(value.get("workflow") in {"ship", "fix"}, "Invalid workflow")
    state.relative_path(value.get("run_id"))
    require(path.parent.name == value["run_id"], "Contract/run directory mismatch")
    if "telemetry_policy" in value:
        policy = value["telemetry_policy"]
        require(isinstance(policy, dict), "telemetry_policy must be an object")
        require(type(policy.get("repair_phase_required")) is bool,
                "telemetry_policy.repair_phase_required must be boolean")
        for flag in ("end_reason_required", "run_local_seals"):
            require(type(policy.get(flag, False)) is bool, f"telemetry_policy.{flag} must be boolean")
    # Absent means resume (legacy behaviour): repairs go to the same author session.
    require(value.get("author_rotation", "resume") in {"capsule", "resume"}, "author_rotation must be capsule or resume")
    repos = value.get("repos")
    require(isinstance(repos, list) and repos and len(set(repos)) == len(repos), "Invalid repos")
    for repo in repos:
        state.relative_path(repo)
        root = value.get("repo_paths", {}).get(repo)
        require(isinstance(root, str) and Path(root).is_absolute(),
                f"Missing absolute repo path: {repo}")
    read_excludes = value.get("read_excludes", {})
    require(isinstance(read_excludes, dict) and set(read_excludes) <= set(repos), "Invalid read_excludes")
    for paths in read_excludes.values():
        require(isinstance(paths, list) and len(paths) == len(set(paths)), "Invalid read_excludes paths")
        for excluded_path in paths:
            state.relative_path(excluded_path)
    guard_path(path, value)
    closure_path = guard_path(path.parent / "setup-replacement.json", value)
    require(not guarded_exists(closure_path, value),
            "This setup run has been replaced")
    for repo in repos:
        require(guard_path(value["repo_paths"][repo], value).is_dir(), f"Missing absolute repo path: {repo}")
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
    contract_rules.validate_contract_checks(value, repos, ids, state=state, unique_ids=unique_ids,
                                            store_file=store_file, guard_path=guard_path,
                                            require_local_mode=require_local_mode, check_command=check_command)
    if value["workflow"] == "ship":
        if not slicer_draft and not slicer.validate_binding(state, path, value, read_policy(value)):
            snapshot = absolute_file(value.get("approved_snapshot"), value)
            require(snapshot.resolve().is_relative_to(path.parent.resolve()), "Approved snapshot must be frozen inside run directory")
            require(guarded_sha(snapshot, value) == value.get("plan_sha256"), "Approved snapshot hash mismatch")
            require(guarded_sha(absolute_file(value.get("plan_path"), value), value) == value["plan_sha256"],
                    "Approved plan changed before completion")
    else:
        require(not {"slicer_proposals", "slicer_telemetry"} & value.keys(), "Slicer requires a ship contract")
        brief = value.get("acceptance", {})
        for field in ("original_scenario", "expected_behavior", "non_goals"):
            state.text(brief.get(field), field)
        require(brief.get("mode") in {"reproduced-bug", "improvement", "unavailable-baseline"},
                "Invalid fix acceptance mode")
        scenario_ids = set(brief.get("criterion_ids", []))
        mandatory_ids = {c["id"] for c in value["criteria"] if c["mandatory"]}
        require(scenario_ids and scenario_ids <= mandatory_ids, "Fix scenario needs mandatory acceptance criteria")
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
    return value


def check_command(entry):
    """Canonical command identity: argv is quoted exactly once, so no outer shell can re-expand it."""
    if "argv" in entry:
        return shlex.join(entry["argv"])
    state.text(entry.get("command"), "check command")
    return entry["command"]


def spec(value, repo, identifier):
    for item in value["criteria"]:
        if item["id"] == identifier and repo in item["repos"]:
            return item
    for group in ("required_gates", "pre_review_checks", "preflight_checks"):
        for item in value[group][repo]:
            if item["id"] == identifier:
                return item
    for item in value.get("prerequisites", []):
        if item["id"] == identifier and item["repo"] == repo:
            return item
    raise ValueError(f"Unknown criterion/check ID: {repo}/{identifier}")


def manifest(value, repo, path):
    result = state.checked_manifest(absolute_file(path, value), loader=lambda item: guarded_load(item, value))
    require(result["repo_path"] == str(guard_path(value["repo_paths"][repo], value).resolve()), "Wrong manifest repo")
    return result


def fresh(value, repo, path, scope, excludes=()):
    recorded = manifest(value, repo, path)
    read_excludes = repo_read_excludes(value, repo)
    state.match_source(recorded, state.capture(value["repo_paths"][repo], scope, excludes, read_excludes,
                                             policies=read_policy(value)), read_excludes)
    return recorded


def source_names(value, repo):
    return state.PathNames(guard_path(value["repo_paths"][repo], value).resolve(), repo_read_excludes(value, repo))


def event_manifest(value, repo, event):
    source = manifest(value, repo, event["source_manifest"])
    require(source["fingerprint"] == event["source_fingerprint"], "Source manifest does not match state fingerprint")
    return source


def review_source_matches(value, repo, previous, events, final):
    fingerprint = previous.get("review_fingerprint")
    if fingerprint == final["fingerprint"]:
        return True
    for _, _, event in reversed(events):
        if (event["status"] in {"reviewed", "reviewed-with-findings"}
                and event.get("review_path") == previous.get("review_path")
                and event.get("source_fingerprint") == fingerprint):
            return state.same_source(event_manifest(value, repo, event), final,
                                     repo_read_excludes(value, repo))
    return False


def deliverable_service():
    return deliverables.Deliverables(state, _artifact_access, _store_bindings, store, VERSION,
                                     bound, unique_ids, artifact_reference)


def deliverable_selection(value, repo, slice_item=None, criterion_ids=None):
    return deliverables.deliverable_selection(value, repo, slice_item, criterion_ids, require=require)


def snapshot_deliverables(contract_path, repo, out_dir, criterion_ids=None, *, slice_item=None):
    value = contract(contract_path)
    require_unreserved(value, contract_path, repo)
    return deliverable_service().snapshot_deliverables(value, repo, out_dir, criterion_ids, slice_item=slice_item)


def artifact_reference(path):
    return {"path": str(path), "sha256": sha(path)}


def evidence_binding_service():
    return evidence_bindings.EvidenceBindings(state, _artifact_access, _check_inputs, check_command, bound,
                                               guarded_sha, guarded_load)


def checked_reference(value, reference):
    return evidence_binding_service().checked_reference(value, reference)


def validate_input_binding(value, repo, record, *, historical=False):
    return evidence_binding_service().validate_input_binding(value, repo, record, historical=historical)


def read_deliverable_manifest(value, repo, path, *, slice_item=None, criterion_ids=None):
    return deliverable_service().read_deliverable_manifest(value, repo, path, slice_item=slice_item,
                                                           criterion_ids=criterion_ids)


def validate_deliverable_row(value, entry, row, *, historical=False):
    return deliverable_service().validate_deliverable_row(value, entry, row, historical=historical)


def validate_deliverables(value, repo, path, criterion_ids=None, *, slice_item=None, historical=False):
    return deliverable_service().validate_deliverables(value, repo, path, criterion_ids, slice_item=slice_item,
                                                        historical=historical)


def deliverable_binding(value, repo, path, *, slice_item=None):
    return deliverable_service().deliverable_binding(value, repo, path, slice_item=slice_item)


def validate_delivery_reference(value, repo, record, *, historical=False):
    reference = record.get("deliverable_binding")
    if reference is None:
        return
    path = checked_reference(value, reference)
    require(str(path) in record["artifact_paths"], "Deliverable manifest must be sealed in evidence")
    scope = state.load(path).get("scope")
    require(isinstance(scope, dict), "Evidence needs a staged deliverable manifest")
    item = None
    if scope.get("scope") == "slice":
        item = selected_slice(value, repo, scope.get("slice_id"), value["slice_schedules"][repo]["path"])
    validate_deliverables(value, repo, str(path), slice_item=item, historical=historical)


def match_delivery_reference(record, expected):
    return evidence_binding_service().match_delivery_reference(record, expected)


def bound(value, repo, record):
    require(isinstance(record, dict), "Bound artifact must be an object")
    require(record.get("schema_version") == VERSION and record.get("run_id") == value["run_id"]
            and record.get("repo") == repo, "Wrong artifact version/run/repo")


def seal_files(paths, value=None):
    return {str(absolute_file(p, value)): (guarded_sha(p, value) if value is not None else sha(p)) for p in paths}


def extend_seals(value, previous, paths, delivery):
    additions = seal_files(paths, value if value.get("external_stores") else None)
    if delivery is not None:
        require(additions.get(delivery["path"]) == delivery["sha256"], "Deliverable manifest changed during validation")
    prior = previous.get("artifact_hashes", {})
    if value.get("external_stores") or staged_deliverables(value, previous.get("repo")):
        root = Path(value["_contract_path"]).parent
        require(all(prior.get(path, digest) == digest for path, digest in additions.items()
                    if Path(path).is_relative_to(root)), "Previously sealed run artifact changed during validation")
    return {**prior, **additions}


def check_seals(seals, value=None, *, verified=None):
    for path, expected in seals.items():
        if verified is not None and path in verified:
            require(verified[path] == expected, f"Conflicting immutable artifact seals: {path}")
            continue
        source = absolute_file(path, value)
        require((guarded_sha(source, value) if value is not None else sha(source)) == expected,
                f"Immutable artifact changed: {path}")
        if verified is not None:
            verified[path] = expected


def check_event_seals(value, repo, event, inherited_seals=None, *, verified=None):
    """Keep proof files immutable while source snapshots advance through authorized edits."""
    seals = event.get("artifact_hashes", {})
    source_manifest_path = event.get("source_manifest")
    if not source_manifest_path:
        check_seals(seals, value, verified=verified)
        return list(seals)

    historical = manifest(value, repo, source_manifest_path)
    names = source_names(value, repo)
    repo_root = names.root
    historical_files = historical["files"]
    inherited_seals = inherited_seals or {}
    immutable = {}
    for path, expected in seals.items():
        if (verified is not None and verified.get(path) == expected
                and inherited_seals.get(path) == expected):
            # The prior event already binds the path, including when it later
            # enters source scope. A fresh guarded hash still runs at the barrier.
            immutable[path] = expected
            continue
        candidate = guarded_resolve(path, value)
        if not candidate.is_relative_to(repo_root):
            immutable[path] = expected
            continue
        relative = candidate.relative_to(repo_root).as_posix()

        source_entry = historical_files.get(relative)
        if source_entry is None:
            candidates = {p: record for p, record in historical_files.items()
                          if state.spelling_key(p) == state.spelling_key(relative)}
            if candidates:
                source_entry = names.files(candidates).get(names.key(relative))
        if source_entry and source_entry.get("kind") == "file" and source_entry.get("sha256"):
            historically_bound = source_entry["sha256"] == expected
            inherited_bound = inherited_seals.get(path) == expected
            require(historically_bound or inherited_bound,
                    f"Source artifact seal does not match its historical manifest or prior state: {path}")
            continue
        immutable[path] = expected

    check_seals(immutable, value, verified=verified)
    return list(immutable)


def execution_binding(record, value=None):
    return evidence_binding_service().execution_binding(record, value)


def evidence_proof_service():
    access = evidence_proofs.EvidenceProofAccess(
        unique_ids=unique_ids,
        spec=spec,
        check_command=check_command,
        check_seals=check_seals,
        requirement_amendment_suffix=requirement_amendment_suffix,
        amended_execution_binding=amended_execution_binding,
        amended_static_binding=amended_static_binding,
        validate_delivery_reference=validate_delivery_reference,
        capture_policy=capture_policy,
        manifest=manifest,
        fresh=fresh,
        event_manifest=event_manifest,
        bound=bound)
    return evidence_proofs.EvidenceProofs(state, _artifact_access, evidence_binding_service(), access)


def proof(value, repo, path, final, identifier, producer=None, expected_status="passed", *, historical_seals=None,
          delivery=UNSPECIFIED_DELIVERY):
    return evidence_proof_service().proof(value, repo, path, final, identifier, producer, expected_status,
                                          historical_seals=historical_seals, delivery=delivery)


def gate_failure_proof(value, repo, path, previous, *, historical_seals=None):
    return evidence_proof_service().gate_failure_proof(value, repo, path, previous, historical_seals=historical_seals)


def finding_proof(value, repo, path, final, identifier, kind, historical_seals=None):
    return evidence_proof_service().finding_proof(value, repo, path, final, identifier, kind, historical_seals)


def applied_findings(value, repo, path, review_path, final, historical_seals=None):
    return evidence_proof_service().applied_findings(value, repo, path, review_path, final, historical_seals)


def check_set(value, repo, group, paths, final, *, delivery=UNSPECIFIED_DELIVERY):
    return evidence_proof_service().check_set(value, repo, group, paths, final, delivery=delivery)


def has_bound_pre_review(value, repo):
    return staged_deliverables(value, repo) or any(
        check.get("external_input_stores") for check in value["pre_review_checks"][repo])


def has_bound_gates(value, repo):
    return has_bound_pre_review(value, repo) or any(
        check.get("external_input_stores") for check in value["required_gates"][repo])


def recheck_pre_review(value, repo, event, final, delivery):
    if has_bound_pre_review(value, repo):
        return check_set(value, repo, "pre_review_checks", event.get("pre_review_evidence_paths"), final,
                         delivery=delivery)
    return []


def stale_binding(value, repo, event, *, slice_item=None):
    if not (has_bound_pre_review(value, repo) if slice_item is not None else has_bound_gates(value, repo)):
        return False
    try:
        delivery, _ = deliverable_binding(value, repo, event.get("deliverable_manifest_path"), slice_item=slice_item)
        recheck_pre_review(value, repo, event, event_manifest(value, repo, event), delivery)
        if slice_item is None:
            check_slice_delivery(value, repo, event.get("slice_gate_path"), event.get("deliverable_manifest_path"))
            for proof_path in event.get("gate_evidence_paths", []):
                proof_record = state.load(absolute_file(proof_path, value))
                validate_input_binding(value, repo, proof_record)
    except (OSError, ValueError):
        return True
    return False


def recorded_binding_recheck(value, repo, event, previous, *, slice=False):
    if event.get("status") != "edited-unverified" or event.get("action") != "binding-recheck":
        return False
    allowed = {"pre-review-passed", "reviewed"} if slice else {"pre-review-passed", "reviewed", "gates-passed", "verified"}
    require(previous.get("status") in allowed and not previous.get("review_acceptance_path")
            and (has_bound_pre_review(value, repo) if slice else has_bound_gates(value, repo)),
            "Invalid historical binding recheck boundary")
    require(state.same_source(event_manifest(value, repo, previous), event_manifest(value, repo, event),
                              repo_read_excludes(value, repo)), "Historical binding recheck changed source")
    return True


def check_delivery(value, repo, group, path=None, *, slice_item=None):
    if group == "preflight_checks":
        require(path is None and slice_item is None, "Preflight has no deliverable scope")
        return None
    if group == "required_gates":
        require(slice_item is None, "Required gates apply to the whole repo")
        if has_bound_pre_review(value, repo):
            events = history(Path(value["_contract_path"]).parent / repo, value)
            require(events and events[-1][2]["status"] in {"reviewed", "reviewed-with-findings", "gates-passed"},
                    "Required gates need current whole-repo review")
            latest = events[-1][2]
            expected = latest.get("deliverable_manifest_path")
            require(path is None or path == expected, "Required gates need the reviewed deliverable manifest")
            checked = state.load(absolute_file(latest["review_path"], value))
            reference, _ = deliverable_binding(value, repo, expected)
            if reference is not None:
                match_delivery_reference(checked, reference)
                require(latest.get("artifact_hashes", {}).get(expected) == reference["sha256"],
                        "Reviewed deliverable manifest seal changed")
            recheck_pre_review(value, repo, latest, event_manifest(value, repo, latest), reference)
            check_slice_delivery(value, repo, latest.get("slice_gate_path"), expected)
            return reference
    if path is not None or staged_deliverables(value, repo):
        return deliverable_binding(value, repo, path, slice_item=slice_item)[0]
    return None


def preflight(value, repo, path, initial):
    result = state.load(absolute_file(path, value))
    bound(value, repo, result)
    require(result.get("status") in {"passed", "blocked"}, "Invalid preflight status")
    sealed = [path]
    if result["status"] == "passed":
        sealed += check_set(value, repo, "preflight_checks", result.get("evidence_paths"), initial)
        for item in value.get("prerequisites", []):
            if item["repo"] == repo:
                require(item["evidence_paths"], "Missing prerequisite evidence")
                sealed += proof(value, repo, item["evidence_paths"][-1], initial,
                                item["id"], "orchestrator")
    else:
        state.text(result.get("reason"), "preflight blocker")
    return result, sealed


def criteria_for(value, repo):
    return [x for x in value["criteria"] if repo in x["repos"] and x["mandatory"]
            and x.get("assessment_repo", repo) == repo]


def matrix(value, repo, path, final):
    record = state.load(absolute_file(path, value))
    bound(value, repo, record)
    entries = record.get("criteria")
    require(isinstance(entries, list), "Missing completion matrix")
    ids = [e.get("criterion_id") for e in entries]
    require(len(set(ids)) == len(ids), "Duplicate matrix criteria")
    required = {c["id"] for c in criteria_for(value, repo)}
    require(required <= set(ids), "Incomplete implementation matrix")
    sealed = [path]
    for entry in entries:
        spec(value, repo, entry["criterion_id"])
        require(entry.get("status") in {"verified", "unverified"}, "Invalid matrix status")
        for field in ("implementation", "assertion", "reason"):
            state.text(entry.get(field), "matrix " + field)
        require(isinstance(entry.get("evidence_paths"), list), "Missing matrix evidence list")
        if entry["status"] == "verified":
            require(entry["evidence_paths"], "Verified matrix row lacks proof")
        for evidence_path in entry["evidence_paths"]:
            evidence_status = state.load(absolute_file(evidence_path, value)).get("status")
            if entry["status"] == "verified":
                evidence_status = "passed"
            require(evidence_status in {"passed", "failed", "unverified"}, "Invalid evidence status")
            sealed += proof(value, repo, evidence_path, final, entry["criterion_id"], expected_status=evidence_status)
    return sealed


def submission_evidence_errors(value, repo, path, final, key):
    record = state.load(absolute_file(path, value))
    bound(value, repo, record)
    entries = record.get(key)
    require(isinstance(entries, list), "Missing matrix rows")
    errors = []
    for entry in entries:
        identifier = entry.get("criterion_id")
        try:
            spec(value, repo, identifier)
            paths = entry.get("evidence_paths")
            require(isinstance(paths, list), "Missing matrix evidence list")
            require(entry.get("status") != "verified" or paths, "Verified matrix row lacks proof")
        except (ValueError, TypeError, KeyError) as error:
            errors.append(f"{identifier}: {error}")
            continue
        for path in paths:
            try:
                status = state.load(absolute_file(path, value)).get("status")
                if entry.get("status") == "verified":
                    status = "passed"
                require(status in {"passed", "failed", "unverified"}, "Invalid evidence status")
                proof(value, repo, path, final, identifier, expected_status=status)
            except (ValueError, TypeError, KeyError, OSError) as error:
                errors.append(f"{identifier} / {path}: {error}")
    return errors


def review(value, repo, path, final, scope, prior_paths, run_root=None, evidence_seals=None):
    result = state.load(absolute_file(path, value))
    bound(value, repo, result)
    prior = [state.load(absolute_file(p, value)) for p in prior_paths]
    state.findings(result, repo, result.get("round"), final, prior)
    require(result.get("accepted") is True, "Review was not accepted on stable source")
    coverage = result["coverage"]
    reads, skips = coverage["read"], coverage["skipped"]
    require(all(isinstance(p, str) for p in reads), "Coverage read entries must be paths")
    for entry in skips:
        require(isinstance(entry, dict), "Skipped coverage needs path/reason")
        state.relative_path(entry.get("path"))
        state.text(entry.get("reason"), "skipped coverage reason")
    for p in reads:
        state.relative_path(p)
    covered = reads + [e["path"] for e in skips]
    require(len(set(covered)) == len(covered), "Duplicate review coverage")
    names = source_names(value, repo)
    scope_keys = names.keys(scope)
    require(scope_keys <= names.keys(covered), "Review omits scoped paths")
    passes = coverage.get("mandatory_passes")
    unique_ids(passes, "mandatory passes")
    require(set(value["required_passes"][repo]) <= {p["id"] for p in passes}, "Missing rubric pass")
    for item in passes:
        require(item.get("status") in {"inspected", "not-applicable"}, "Invalid rubric pass")
        state.text(item.get("reason"), "rubric pass reason")
        require(isinstance(item.get("sites"), list), "Rubric pass needs sites")
        if item["status"] == "inspected":
            require(item["sites"], "Inspected pass has no sites")
    sealed = [path]
    old = {f["id"] for f in prior[-1]["findings"]} if prior else set()
    current = {f["id"] for f in result["findings"]}
    dispositions = result.get("dispositions", [])
    ids = [d.get("id") for d in dispositions]
    require(len(set(ids)) == len(ids) and set(ids) == old - current, "Missing closed-finding adjudication")
    for item in dispositions:
        require(item.get("status") in {"resolved", "dismissed"}, "Invalid finding disposition")
        state.text(item.get("reason"), "finding disposition reason")
        require(item.get("evidence_paths"), "Disposition requires evidence")
        original = next(f for f in prior[-1]["findings"] if f["id"] == item["id"])
        kind = original["verification_kind"] if item["status"] == "resolved" else "static"
        for p in item["evidence_paths"]:
            sealed += finding_proof(value, repo, p, final, item["id"], kind)
    for item in result["findings"]:
        require(item.get("verification_kind") in {"static", "empirical"}, "Finding lacks verification kind")
        if names.key(item["file"]) not in scope_keys:
            require(run_root is not None and result.get("finding_path_root") == str(run_root),
                    "Finding must anchor scoped cause or sealed run-local evidence")
            anchor = (run_root / item["file"]).resolve()
            require(anchor.is_relative_to(run_root) and str(anchor) in (evidence_seals or {}),
                    "Finding evidence anchor must be a previously sealed run-local artifact")
            require(anchor.is_file() and sha(anchor) == evidence_seals[str(anchor)],
                    "Finding evidence anchor seal mismatch")
            sealed.append(str(anchor))
        for identifier in item["criterion_ids"]:
            spec(value, repo, identifier)
    return result, sealed


def assessment(value, repo, path, final, initial=None, *, delivery=None):
    result = state.load(absolute_file(path, value))
    bound(value, repo, result)
    if delivery is not None:
        match_delivery_reference(result, delivery)
    delivered_criteria = {identifier for entry in value.get("deliverables", {}).get(repo, [])
                          for identifier in entry["criterion_ids"]}
    allowed = {"checker"} if value["workflow"] == "ship" else {"checker", "orchestrator"}
    require(result.get("producer") in allowed, "Acceptance cannot be self-certified by implementer")
    require(result.get("requirements_match") is True, "Approved requirements not semantically confirmed")
    required_ids = {criterion["id"] for criterion in criteria_for(value, repo)}
    fix_additions = [addition for addition in value.get("_fix_amendments", [])
                     if required_ids & {criterion["id"] for criterion in addition["criteria"]}]
    if fix_additions:
        require(result.get("producer") == "checker", "Added requirements need an independent checker")
        require(result.get("fix_requirement_amendment_sha256s") == [item["sha256"] for item in fix_additions],
                "Checker assessment does not bind all applicable requirement amendments")
        phase_id = result.get("checker_phase_id")
        require(isinstance(phase_id, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", phase_id),
                "Added requirements need a checker phase")
        root = Path(value["_contract_path"]).parent
        start_path = root / "telemetry" / f"{phase_id}-start.json"
        end_path = root / "telemetry" / f"{phase_id}-end.json"
        start = guarded_load(absolute_file(start_path, value), value)
        end = guarded_load(absolute_file(end_path, value), value)
        require(start.get("phase") == end.get("phase") == "checker"
                and start.get("event") == "phase-start" and end.get("event") == "phase-end"
                and end.get("status") == "passed" and end.get("start_sha256") == guarded_sha(start_path, value)
                and start.get("run_id") == end.get("run_id") == value["run_id"]
                and start.get("repo") == end.get("repo") == repo
                and set(result["fix_requirement_amendment_sha256s"]) <= set(start.get("fix_amendment_sha256s", []))
                and end.get("checkpoint_path") == str(absolute_file(path, value))
                and end.get("checkpoint_sha256") == guarded_sha(path, value)
                and isinstance(end.get("agent_id"), str) and bool(end["agent_id"].strip()),
                "Checker phase does not bind the assessment")
        require_independent_checker(value, end["agent_id"])
        handoff = start.get("fix_checker_evidence_hashes")
        require(isinstance(handoff, dict), "Checker phase lacks evidence handoff")
        for row in result.get("criteria", []):
            for evidence_path in row.get("evidence_paths", []):
                evidence = absolute_file(evidence_path, value)
                require(handoff.get(str(evidence)) == guarded_sha(evidence, value),
                        "Checker did not inspect the recorded evidence")
        checker_state = start.get("fix_checker_state")
        require(isinstance(checker_state, dict)
                and checker_state.get("source_fingerprint") == final["fingerprint"],
                "Checker inspected a different source")
        checker_state_path = run_local_evidence_path(checker_state.get("path"), root, value, "Checker state")
        require(checker_state_path.parent == root / repo
                and guarded_sha(checker_state_path, value) == checker_state.get("sha256")
                and any(candidate == checker_state_path for _, candidate, _ in history(root / repo, value)),
                "Checker state binding changed")
    if value.get("_amendment"):
        require(result.get("amendment_sha256") == value["_amendment"]["sha256"],
                "Checker must independently assess the amended requirement")
    rows = result.get("criteria", [])
    ids = [r.get("criterion_id") for r in rows]
    require(len(set(ids)) == len(ids), "Duplicate acceptance assessments")
    require({c["id"] for c in criteria_for(value, repo)} <= set(ids), "Missing acceptance assessment")
    sealed = [path] + ([str(start_path), str(end_path), str(checker_state_path)] if fix_additions else [])
    for row in rows:
        spec(value, repo, row["criterion_id"])
        require(row.get("implementation") == "met" and row.get("verification") == "verified",
                "Acceptance criterion not met and verified")
        state.text(row.get("reason"), "acceptance reasoning")
        require(row.get("evidence_paths"), "Missing acceptance proof")
        for p in row["evidence_paths"]:
            if value["workflow"] == "fix" and row["criterion_id"] in value["acceptance"]["criterion_ids"]:
                require(state.load(absolute_file(p)).get("scenario") == value["acceptance"]["original_scenario"],
                        "Acceptance check exercised a different original scenario")
            sealed += proof(value, repo, p, final, row["criterion_id"], delivery=(
                delivery if delivery is not None and row["criterion_id"] in delivered_criteria else UNSPECIFIED_DELIVERY))
    if value["workflow"] == "fix" and value["acceptance"]["mode"] == "reproduced-bug":
        baseline_path = value["acceptance"].get("before_evidence", {}).get(repo)
        if any(c["id"] in value["acceptance"]["criterion_ids"] for c in criteria_for(value, repo)):
            require(baseline_path, "Reproduced bug needs recorded before failure")
            record = state.load(absolute_file(baseline_path))
            baseline = manifest(value, repo, record["after_manifest"])
            require(initial is not None, "Missing initial source for before failure")
            state.match(baseline, initial)
            require(record.get("scenario") == value["acceptance"]["original_scenario"],
                    "Before check exercised a different scenario")
            scenario_ids = set(value["acceptance"]["criterion_ids"]) & {c["id"] for c in criteria_for(value, repo)}
            for identifier in scenario_ids:
                sealed += proof(value, repo, baseline_path, baseline, identifier, expected_status="failed")
    return sealed


def history(directory, value=None):
    return history_service().history(directory, value)


def prior_lifecycle_event(events):
    return history_service().prior_lifecycle_event(events)


def capture_policy(contract_path, repo):
    """Use only the sealed initialized source scope and exclusions for later captures."""
    events = history(Path(contract_path).resolve().parent / repo)
    if not events:
        return [], []
    initial = events[0][2]
    require(initial.get("status") == "initialized", "Missing initialized source state")
    return initial.get("source_scope", []), initial.get("excludes", [])


def continuity_service():
    access = budget_continuity_rules.ContinuityAccess(
        guarded_load=guarded_load,
        guarded_sha=guarded_sha,
        history=history,
        audit_slice_history=audit_slice_history,
        pending_repo_recovery=pending_repo_recovery,
        validate_history=validate_history,
        timestamp=timestamp,
        lineage_factory=GateFixLineage)
    return budget_continuity_rules.BudgetContinuity(state, _artifact_access, access, REVIEW_FIX_BUDGET)


def continuity_history_seals(item):
    return continuity_service().continuity_history_seals(item)


def lineage_access():
    """Bind history operations for one lineage audit, including recursive validation."""
    return gate_lineage.LineageAccess(read_policy=read_policy, guard_path=guard_path, guarded_resolve=guarded_resolve,
                                      guarded_load=guarded_load, with_read_policy=with_read_policy,
                                      pending_repo_recovery=pending_repo_recovery, history=history,
                                      validate_history=validate_history, require=require,
                                      digest=state.digest, snapshot=GateFixLineage.snapshot)


class GateFixLineage(gate_lineage.GateFixLineage):
    def __init__(self, value, repo, cache=None, *, allow_invalid_telemetry=False):
        super().__init__(value, repo, cache, access=lineage_access(), limit=GATE_FIX_LIMIT,
                         allow_invalid_telemetry=allow_invalid_telemetry)

    @staticmethod
    def snapshot(path, repo, value):
        return (guarded_sha(guard_path(path, value), value), [(event_path.name, guarded_sha(event_path, value))
                                              for _, event_path, _ in history(path.parent / repo, value)])


def check_gate_sources_current(cache):
    for (path, repo, _), (_, _, snapshot, value) in cache.items():
        require(GateFixLineage.snapshot(path, repo, value) == snapshot, "Gate-fix source changed during audit")
        verified = {}
        check_seals(value.get("_audited_seals", {}), value, verified=verified)
        source = Path(value.get("_audited_contract_path", path))
        events = history(source.parent / repo, value)
        require(not pending_repo_recovery(source, value, repo, events),
                "Historical repo has an unsettled partial repair reservation")
        for index, (_, _, event) in enumerate(events):
            recovery_path = event.get("slice_repair_recovery_path")
            if recovery_path:
                references, seals = slice_repair_recovery(
                    source, value, repo, events[:index], recovery_path, event["source_manifest"],
                    event_manifest(value, repo, event), historical_seals=event.get("artifact_hashes", {}),
                    verified=verified)
                require(event.get("slice_gate_path") == references["slice_gate"]
                        and event.get("applied_path") == references["applied"]
                        and set(seals) <= event.get("artifact_hashes", {}).keys(),
                        "Historical slice repair recovery proof changed")
        if events and events[-1][2].get("scope_amendment_path"):
            latest = events[-1][2]
            scope_amendment(source, value, repo, latest["scope_amendment_path"], events,
                            manifest(value, repo, latest["initial_manifest"]))


def check_gate_budget_event(events, index, contract_seal, lineage, expect_budget):
    sequence, path, event = events[index]
    require(path.resolve().parent == path.parent.resolve(), "Gate-fix state is outside its repo history")
    previous = events[index - 1][2] if index else {}
    repair = (event["status"] == "edited-unverified" and event.get("action") == "gate-fix"
              and not event.get("fix_requirement_amendment_applied"))
    if repair:
        require(index > 0, "Gate fix needs a preceding lifecycle state")
        gate_failure_proof(lineage.value, lineage.repo, event.get("gate_failure_path"), previous,
                           historical_seals=event.get("artifact_hashes", {}))
    current = event.get("gate_fix_count", 0)
    require(type(current) is int and current == previous.get("gate_fix_count", 0) + int(repair),
            "Historical gate-fix counter is not derived from repair events")
    require(current <= GATE_FIX_LIMIT, "Historical local gate-fix budget exceeded")
    budget = lineage.summary(current)
    if expect_budget or "gate_fix_budget" in event or "gate_fix_sources_sha256" in event:
        require(state.digest(event.get("gate_fix_budget")) == state.digest(budget)
                and event.get("gate_fix_sources_sha256") == lineage.source_hash(),
                "Historical gate-fix budget disagrees with audited history")
        require(not repair or budget["cumulative_used_attempts"] <= GATE_FIX_LIMIT,
                "Historical cumulative gate-fix budget exceeded")
        if index:
            previous_path = str(events[index - 1][1])
            require(event.get("artifact_hashes", {}).get(previous_path) == sha(previous_path),
                    "Missing or changed gate-fix predecessor seal")
    contract_path, contract_hash = contract_seal
    require(event.get("sequence") == sequence
            and event.get("artifact_hashes", {}).get(contract_path) == contract_hash,
            "Gate-fix history does not bind its sequence and contract")
    return budget


def historical_budget_sources(sources, repo, workflow, current_contract=None, visited_contracts=None,
                              gate_lineage=None, *, value=None):
    """Revalidate prior-run counters cited to carry budget usage into this run."""
    require(isinstance(sources, list) and sources, "Historical budget needs source runs")
    seen, validated, total = set(), [], 0
    for source in sources:
        require(isinstance(source, dict), "Invalid historical budget source")
        contract_path = absolute_file(source.get("contract_path"), value)
        require(current_contract is None or contract_path.resolve() != Path(current_contract).resolve(),
                "Historical budget cannot reference its current run")
        require(contract_path.resolve() not in (visited_contracts or ()),
                "Historical budget reference cycle/current-run ancestry detected")
        require(contract_path.resolve() not in seen, "Duplicate historical budget contract")
        seen.add(contract_path.resolve())
        require(sha(contract_path) == source.get("contract_sha256"),
                "Historical budget contract hash mismatch")
        historical_contract = state.load(contract_path)
        require(contract_path.parent.name == historical_contract.get("run_id"),
                "Historical budget contract/run directory mismatch")
        require(historical_contract.get("workflow") == workflow
                and repo in historical_contract.get("repos", []),
                "Historical budget workflow/repo mismatch")
        inherited = read_policy(value)
        historical_contract = with_read_policy(historical_contract, inherited)
        guard_path(contract_path, historical_contract)
        state_path = absolute_file(source.get("state_path"), historical_contract)
        directory = guard_path(contract_path.parent / repo, historical_contract)
        require(state_path.parent.resolve() == directory.resolve(),
                "Historical budget state is outside its repo history")
        prior_events = history(directory, historical_contract)
        require(not pending_repo_recovery(contract_path, historical_contract, repo, prior_events),
                "Historical repo has an unsettled partial repair reservation")
        require(prior_events and state_path.resolve() == prior_events[-1][1].resolve()
                and sha(state_path) == source.get("state_sha256"),
                "Historical budget state hash/path mismatch")
        audited = (gate_lineage.audit(contract_path, visited_contracts or set()) if gate_lineage is not None
                   else validate_history(contract_path, repo, visited_contracts, inherited_policy=inherited))
        require(state_path.resolve() == Path(audited["state_path"]).resolve()
                and audited["state_sha256"] == source.get("state_sha256")
                and sha(state_path) == source.get("state_sha256"),
                "Historical budget state hash/path mismatch")
        require(audited["run_id"] == source.get("run_id")
                and audited["review_fix_count"] == source.get("used_passes")
                and audited["review_fix_limit"] == source.get("effective_limit"),
                "Historical budget usage differs from audited run")
        used = audited["review_fix_count"]
        require(type(used) is int and used >= 0, "Invalid historical review-fix usage")
        total += used
        validated.append({"run_id": audited["run_id"], "contract_path": str(contract_path),
                          "contract_sha256": sha(contract_path), "state_path": str(state_path),
                          "state_sha256": sha(state_path), "used_passes": used,
                          "effective_limit": audited["review_fix_limit"]})
    return total, validated


def historical_budget_used(grants):
    """Carry non-shrinking historical usage through later grants."""
    return max((item.get("historical_used_passes", 0) for item in grants), default=0)


def audit_slice_history(contract_path, repo, slice_id, *, inherited_policy=(), visited_contracts=(), strict=False,
                        cache=None):
    access = slice_history.SliceHistoryAccess(
        absolute_file=absolute_file,
        audit_review_deferral=audit_review_deferral,
        bound=bound,
        budget_continuity=budget_continuity,
        check_event_seals=check_event_seals,
        check_seals=check_seals,
        guard_path=guard_path,
        guarded_history=guarded_history,
        guarded_load=guarded_load,
        guarded_resolve=guarded_resolve,
        guarded_sha=guarded_sha,
        read_policy=read_policy,
        recorded_binding_recheck=recorded_binding_recheck,
        replacement_chain=replacement_chain,
        require=require,
        reserve_predecessors=reserve_predecessors,
        timestamp=timestamp,
        with_read_policy=with_read_policy)
    return slice_history.audit_slice_history(contract_path, repo, slice_id, inherited_policy=inherited_policy,
                                             visited_contracts=visited_contracts, strict=strict, cache=cache,
                                             access=access, state=state, slicer=slicer, version=VERSION,
                                             transitions=SLICE_TRANSITIONS, review_limit=SLICE_REVIEW_FIX_BUDGET)


def budget_continuity(value, repo, contract_path, slice_id=None, *, visited_contracts=(), gate_lineage=None,
                      slice_cache=None):
    return continuity_service().budget_continuity(value, repo, contract_path, slice_id,
                                                   visited_contracts=visited_contracts, gate_lineage=gate_lineage,
                                                   slice_cache=slice_cache)


def history_seal(source, key):
    return continuity_service().history_seal(source, key)


def recovery_continuity(value, repo, item, slice_id, visited, gate_lineage):
    return continuity_service().recovery_continuity(value, repo, item, slice_id, visited, gate_lineage)


def related_run_service():
    access = related_runs.RelatedRunAccess(
        history=history,
        audit_slice_history=audit_slice_history,
        budget_continuity=budget_continuity,
        checked_slice_schedule=checked_slice_schedule,
        history_seal=history_seal,
        guarded_entries=guarded_entries,
        guarded_history=guarded_history,
        guarded_load=guarded_load,
        guarded_names=guarded_names,
        guarded_sha=guarded_sha,
        replacement_chain=replacement_chain,
        reserve_predecessors=reserve_predecessors,
        validate_history=validate_history,
        review_budget=review_budget,
        lineage_factory=GateFixLineage)
    return related_runs.RelatedRunAudit(state, _artifact_access, access)


def check_related_budgets(value, repo, contract_path, *, excluded_related_runs=(), related_inputs=None,
                          lineage_cache=None):
    return related_run_service().check_related_budgets(value, repo, contract_path,
        excluded_related_runs=excluded_related_runs, related_inputs=related_inputs, lineage_cache=lineage_cache)


def check_replacement_slice_coverage(value, repo, contract_path, related_paths, carried, *, lineage_cache=None):
    return related_run_service().check_replacement_slice_coverage(
        value, repo, contract_path, related_paths, carried, lineage_cache=lineage_cache)


def collect_setup_replacements(value, contract_path, repo, *, lineage=None, lineage_cache=None):
    return related_run_service().collect_setup_replacements(value, contract_path, repo, lineage=lineage,
                                                             lineage_cache=lineage_cache)


def all_setup_replacements(value, contract_path, *, lineage_cache=None):
    return related_run_service().all_setup_replacements(value, contract_path, lineage_cache=lineage_cache)


def review_budget(events, contract_path=None, value=None, repo=None, visited_contracts=None, *,
                  gate_lineage=None, certificate=None):
    access = review_budget_rules.ReviewBudgetAccess(
        absolute_file=absolute_file,
        bound=bound,
        budget_continuity=budget_continuity,
        check_gate_budget_event=check_gate_budget_event,
        continuity_history_seals=continuity_history_seals,
        fix_amendment_records=fix_amendment_records,
        guarded_load=guarded_load,
        historical_budget_sources=historical_budget_sources,
        prior_lifecycle_event=prior_lifecycle_event,
        read_policy=read_policy,
        require=require,
        sha=sha,
        timestamp=timestamp,
        with_read_policy=with_read_policy)
    return review_budget_rules.review_budget(events, contract_path, value, repo, visited_contracts,
                                              gate_lineage=gate_lineage, certificate=certificate, access=access,
                                              state=state, version=VERSION, standard_limit=REVIEW_FIX_BUDGET)


def apply_budget_grant(contract_path, value, repo, request, events, previous, data, recovery_path=None, *,
                       gate_lineage=None):
    """Validate a user's one-time run-local grant and return its sealed summary."""
    require(events and (request.get("status") != "edited-unverified" or recovery_path),
            "Grant application needs an existing state")
    path = absolute_file(request.get("budget_grant_path"))
    run_root = Path(contract_path).parent.resolve()
    require(path.resolve().is_relative_to(run_root), "Review-budget grant must be run-local")
    grant = state.load(path)
    bound(value, repo, grant)
    require(grant.get("workflow") == value["workflow"], "Wrong grant workflow")
    require(grant.get("contract_sha256") == sha(contract_path), "Grant contract binding mismatch")
    require(grant.get("approved_by") == "user", "Review-budget grant must be approved by the user")
    state.text(grant.get("reason"), "review-budget grant reason")
    state.text(grant.get("user_authorization"), "explicit user authorization")
    state.text(grant.get("approval_question"), "approval question")
    extra = grant.get("additional_passes")
    require(type(extra) is int and extra > 0, "Grant needs positive integer additional_passes")
    historical_sources = grant.get("historical_budget_sources", [])
    if recovery_path:
        require(grant.get("slice_repair_recovery_sha256") == sha(recovery_path) and not historical_sources,
                "Recovery grant must bind the recovery proof and preserve historical budget sources")
    else:
        require("slice_repair_recovery_sha256" not in grant, "Recovery grant needs a slice repair recovery")
    requested_historical, validated_sources = (historical_budget_sources(
        historical_sources, repo, value["workflow"], contract_path,
        {Path(contract_path).resolve()}, gate_lineage, value=value) if historical_sources else (0, []))
    require(grant.get("historical_used_passes", 0) == requested_historical,
            "Historical budget usage total mismatch")
    require(historical_sources == validated_sources, "Historical budget source snapshot mismatch")
    approved = timestamp(grant.get("approved_at"))
    prior_path = events[-1][1]
    require(grant.get("previous_state_path") == str(prior_path)
            and grant.get("previous_state_sha256") == sha(prior_path), "Grant is bound to another state")
    require(timestamp(previous["at"]) <= approved <= timestamp(data["at"]),
            "Grant approval timestamp is stale or in the future")
    current_limit, prior_grants = review_budget(events, contract_path, value, repo)
    continuity = budget_continuity(value, repo, contract_path)
    require(not (continuity and historical_sources), "Cannot combine continuity and legacy historical sources")
    prior_historical = historical_budget_used(prior_grants)
    if historical_sources:
        require(requested_historical >= prior_historical, "Historical budget carryover cannot shrink")
    else:
        requested_historical = prior_historical
    historical_used = max(requested_historical, prior_historical)
    if not historical_sources and prior_historical:
        validated_sources = next(item["historical_budget_sources"] for item in reversed(prior_grants)
                                 if item.get("historical_used_passes", 0))
    prior_grants_used = sum(item["additional_passes"] for item in prior_grants)
    require((previous.get("review_fix_count", 0) >= current_limit if continuity else
             previous.get("review_fix_count", 0) + historical_used >= REVIEW_FIX_BUDGET + prior_grants_used),
            "Cumulative review-fix budget is not exhausted")
    require(all(item.get("previous_state_path") != str(prior_path) for item in prior_grants),
            "A grant was already issued for this state")
    require(recovery_path or data["source_fingerprint"] == previous["source_fingerprint"],
            "Grant cannot accompany source edits")
    for key in ("scope", "scope_path", "source_scope", "source_scope_path", "initial_manifest", "baseline_dir",
                "current_author_agent_id", "original_agent_id", "gate_fix_count", "latest_review_round"):
        require(data.get(key, previous.get(key)) == previous.get(key), f"Grant cannot change {key}")
    require(not {"applied_path", "gate_failure_path", "capsule_handoff", "matrix_path", "assessment_path",
                 "gate_evidence_paths", "pre_review_evidence_paths"} & set(request),
            "Grant application cannot include repair or replacement artifacts")

    before = previous["status"]
    if before == "needs-fix":
        target = "needs-fix"
        require(grant.get("purpose") == "review-fix", "needs-fix continuation requires review-fix grant")
        context = previous
    elif before in {"reviewed", "reviewed-with-findings", "gates-passed", "verified"}:
        target = before
        require(grant.get("purpose") == "plan-gap", "Plan-gap continuation needs a plan-gap grant")
        context = previous
    elif before == "capped":
        require(len(events) >= 2, "Capped state has no resumable context")
        context = prior_lifecycle_event(events)[2]
        target = context.get("status")
        require(target in {"needs-fix", "reviewed", "reviewed-with-findings", "gates-passed", "verified"},
                "Capped state has no resumable review or plan-gap context")
        require(grant.get("purpose") == ("review-fix" if target == "needs-fix" else "plan-gap"),
                "Grant purpose does not match capped state")
    else:
        raise ValueError("Review-budget grant can only continue needs-fix or capped state")
    if recovery_path:
        require(before == "needs-fix", "Recovery grant must start at needs-fix")
        target = "edited-unverified"
    require(request.get("status") == target, "Grant transition must preserve its review context")
    review_path = context.get("review_path")
    require(grant.get("review_path") == review_path and review_path, "Grant review binding mismatch")
    require(grant.get("review_sha256") == sha(review_path), "Grant review seal mismatch")
    require(grant.get("review_round") == context.get("latest_review_round"), "Grant review round mismatch")
    if grant["purpose"] == "review-fix":
        review = state.load(absolute_file(review_path))
        finding_ids = sorted(item["id"] for item in review["findings"])
        require(finding_ids and grant.get("finding_ids") == finding_ids,
                "Grant finding scope differs from open findings")
        require(not grant.get("criterion_ids"), "Review-fix grant cannot claim plan-gap criteria")
    else:
        criterion_ids = grant.get("criterion_ids")
        require(isinstance(criterion_ids, list) and criterion_ids
                and all(item in {c["id"] for c in value["criteria"] if repo in c["repos"]}
                        for item in criterion_ids), "Plan-gap grant needs valid criterion_ids")
        require(not grant.get("finding_ids"), "Plan-gap grant cannot claim review findings")
        assessment_path = grant.get("assessment_path")
        assessment_hash = grant.get("assessment_sha256")
        require((assessment_path is None) == (assessment_hash is None),
                "Plan-gap assessment reference needs both path and SHA-256")
        if assessment_path is not None:
            assessment_file = absolute_file(assessment_path)
            require(assessment_file.resolve().is_relative_to(run_root)
                    and sha(assessment_file) == assessment_hash, "Plan-gap assessment binding mismatch")
            require(context.get("assessment_path") in {None, str(assessment_file)},
                    "Plan-gap assessment differs from current lifecycle context")
    require(all(old.get("budget_grant", {}).get("path") != str(path) for _, _, old in events),
            "Review-budget grant already consumed")
    return target, {"path": str(path), "sha256": sha(path), "additional_passes": extra,
                    "reason": grant["reason"], "approved_by": grant["approved_by"],
                    "approved_at": grant["approved_at"], "user_authorization": grant["user_authorization"],
                    "approval_question": grant["approval_question"], "purpose": grant["purpose"],
                    "finding_ids": grant.get("finding_ids", []),
                    "criterion_ids": grant.get("criterion_ids", []),
                    "assessment_path": grant.get("assessment_path"),
                    "assessment_sha256": grant.get("assessment_sha256"),
                    **({"historical_used_passes": historical_used,
                        "historical_budget_sources": validated_sources} if historical_used else {})}


def repair_phase(contract_path, value, repo, request, events, expected_current_agent=None):
    """Validate recorded repair boundaries, not dispatch order or successful proof."""
    identifier = request.get("repair_phase_id")
    require(isinstance(identifier, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", identifier)
            and identifier not in {".", ".."}, "Repair needs current request repair_phase_id")
    for included in value["repos"]:
        for _, _, event in history(Path(contract_path).parent / included):
            require(not (event.get("status") == "edited-unverified"
                         and event.get("repair_phase_id") == identifier), "Repair phase already used")
    previous_path, previous = events[-1][1:]
    implementations = [(path, event) for _, path, event in events if event.get("status") == "implemented"]
    require(implementations, "Repair needs original implementation state")
    original_path, original = implementations[0]
    agent = original.get("original_agent_id")
    state.text(agent, "original implementer agent ID")
    require(previous.get("original_agent_id") == agent, "Repair original implementer identity changed")
    # Without rotation the current author is the original; a capsule handoff moves the repair to a new author.
    current = expected_current_agent or previous.get("current_author_agent_id") or agent
    handoff = request.get("capsule_handoff")
    # The start is recorded before the spawn, so it names the predecessor and the capsule; only the end
    # names the new author. Without a handoff both events name the current author.
    start_agent = current
    end_agent = handoff["new_agent_id"] if handoff else current
    if "slice_id" in request:
        # Sliced runs: the fix goes to the author of that slice, whose identity was recorded on implementation.
        start_agent = end_agent = (original.get("slice_authors") or {}).get(request["slice_id"])
        state.text(start_agent, "slice author agent ID")
    directory = Path(contract_path).parent / "telemetry"
    paths = [directory / f"{identifier}-{suffix}.json" for suffix in ("start", "end")]
    start, end = [state.load(absolute_file(p)) for p in paths]
    action = request["action"]
    expected = {"schema_version": VERSION, "run_id": value["run_id"], "workflow": value["workflow"],
                "repo": repo, "phase_id": identifier, "action": action,
                "phase": "gate-fix" if action == "gate-fix" else "review-fix",
                "previous_state_path": str(previous_path), "previous_state_sha256": sha(previous_path)}
    if handoff:
        expected["capsule_path"] = str(absolute_file(handoff["capsule_path"]))
    counter = "attempt" if action == "gate-fix" else "round"
    expected[counter] = (previous.get("gate_fix_count", 0) + 1 if counter == "attempt"
                         else previous.get("latest_review_round", 0))
    for record, event, agent_id in ((start, "phase-start", start_agent), (end, "phase-end", end_agent)):
        binding = {**expected, "agent_id": agent_id}
        require(isinstance(record, dict) and all(record.get(k) == v for k, v in binding.items())
                and record.get("event") == event, "Repair phase binding mismatch")
    require(end.get("start_sha256") == sha(paths[0]), "Repair phase start hash mismatch")
    require(timestamp(previous["at"]) <= timestamp(start.get("at")) <= timestamp(end.get("at"))
            <= datetime.now(timezone.utc), "Repair phase timestamp is stale, future or reversed")
    require(end.get("status") in {"passed", "failed", "blocked", "interrupted"},
            "Repair phase is not closed with an actual result status")
    prior_boundaries = start.get("prior_repair_boundaries", {})
    require(isinstance(prior_boundaries, dict), "Invalid prior repair boundary bindings")
    for path, expected_hash in prior_boundaries.items():
        boundary = absolute_file(path, value)
        require(boundary.parent == directory and guarded_sha(boundary, value) == expected_hash,
                "Prior repair boundary changed")
    return [str(p) for p in paths] + [str(previous_path), str(original_path), *prior_boundaries]


def capsule_handoff(contract_path, value, repo, request, previous, events, current, fingerprint, slice_id=None):
    """Validate a fresh-author handoff from a run-local capsule; returns (sealed paths, new author)."""
    handoff = request["capsule_handoff"]
    require(value.get("author_rotation") == "capsule", "Capsule handoff needs author_rotation: capsule")
    require(isinstance(handoff, dict) and set(handoff) == {"capsule_path", "new_agent_id"},
            "Capsule handoff needs capsule_path and new_agent_id")
    state.text(handoff["new_agent_id"], "new author agent ID")
    require(handoff["new_agent_id"] != current, "Handoff must change the author")
    paths = check_repair_capsule(contract_path, value, repo, handoff["capsule_path"], events, current, fingerprint, slice_id)
    return paths, handoff["new_agent_id"]


def check_repair_capsule(contract_path, value, repo, path, events, current, fingerprint, slice_id=None, *,
                         require_local_manifest=False):
    capsule_file = (run_local_evidence_path(path, Path(contract_path).parent, value, "Repair capsule")
                    if require_local_manifest else absolute_file(path))
    require(capsule_file.resolve().is_relative_to(Path(contract_path).parent.resolve()),
            "Capsule must be run-local")
    capsule = guarded_load(capsule_file, value) if require_local_manifest else state.load(capsule_file)
    bound(value, repo, capsule)
    require(capsule.get("written_by") == current, "Capsule must be written by the current author")
    require(capsule.get("source_fingerprint") == fingerprint, "Capsule is stale for the recorded source")
    if slice_id is not None:
        require(capsule.get("slice_id") == slice_id, "Capsule belongs to another slice")
    require(not any(event.get("capsule_handoff", {}).get("capsule_path") == str(capsule_file)
                    for _, _, event in events), "Capsule already consumed by a handoff")
    for _, _, event in events:
        if not event.get("repo_repair_recovery_path"):
            continue
        recovery = guarded_load(absolute_file(event["repo_repair_recovery_path"], value), value)
        phase_id = recovery.get("phase_id")
        require(isinstance(phase_id, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", phase_id)
                and phase_id not in {".", ".."}, "Invalid recovered repair phase")
        start = guarded_load(Path(contract_path).parent / "telemetry" / f"{phase_id}-start.json", value)
        used = start.get("capsule_path")
        require(not used or guarded_resolve(used, value) != guarded_resolve(capsule_file, value),
                "Capsule already consumed by a partial repair handoff")
        if recovery.get("kind") == "ship-repo-partial-retry-continuation-v1":
            for artifact in recovery.get("artifact_hashes", {}):
                artifact_path = Path(artifact)
                if (guarded_resolve(artifact_path.parent, value)
                        != guarded_resolve(Path(contract_path).parent / "telemetry", value)
                        or not artifact_path.name.endswith("-start.json")):
                    continue
                boundary = guarded_load(artifact_path, value)
                used = boundary.get("capsule_path")
                require(not used or guarded_resolve(used, value) != guarded_resolve(capsule_file, value),
                        "Capsule already consumed by a partial repair handoff")
    if require_local_manifest:
        used_paths = (event.get("capsule_handoff", {}).get("capsule_path") for _, _, event in events)
        require(not any(isinstance(used, str) and Path(used).resolve() == capsule_file.resolve()
                        for used in used_paths), "Capsule already consumed by a handoff")
    manifest_file = (run_local_evidence_path(capsule["manifest_path"], Path(contract_path).parent, value,
                                             "Repair capsule manifest") if require_local_manifest
                     else absolute_file(capsule["manifest_path"]))
    loader = (lambda path: guarded_load(path, value)) if require_local_manifest else state.load
    require(state.checked_manifest(manifest_file, loader=loader)["fingerprint"] == fingerprint,
            "Capsule manifest differs from the recorded source")
    return [str(capsule_file), str(manifest_file)]


def phase_binding_recovery(contract_path, value, repo, request, events, final):
    """Recover one malformed fresh-author phase pair without editing immutable telemetry."""
    path = absolute_file(request.get("phase_binding_recovery_path"))
    root = Path(contract_path).parent.resolve()
    require(path.resolve().is_relative_to(root), "Phase-binding recovery must be run-local")
    recovery = state.load(path)
    bound(value, repo, recovery)
    require(recovery.get("kind") == "ship-phase-binding-recovery-v1"
            and recovery.get("reason") == "fresh-author handoff capsule_path was omitted from immutable phase events"
            and isinstance(recovery.get("user_authorization"), str) and recovery["user_authorization"].strip(),
            "Invalid phase-binding recovery declaration")
    require(len(events) >= 3 and events[-1][2].get("status") == "blocked"
            and prior_lifecycle_event(events)[2].get("status") == "needs-fix", "Recovery requires blocked state after needs-fix")
    blocked_path, blocked = events[-1][1], events[-1][2]
    previous_path, previous = prior_lifecycle_event(events)[1:]
    require(recovery.get("blocked_state_path") == str(blocked_path)
            and recovery.get("blocked_state_sha256") == sha(blocked_path)
            and recovery.get("preceding_state_path") == str(previous_path)
            and recovery.get("preceding_state_sha256") == sha(previous_path),
            "Recovery state binding mismatch")
    identifier = recovery.get("phase_id")
    require(isinstance(identifier, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", identifier)
            and identifier not in {".", ".."} and recovery.get("capsule_path"),
            "Recovery must name the recorded repair phase and capsule")
    start_path = root / "telemetry" / f"{identifier}-start.json"
    end_path = root / "telemetry" / f"{identifier}-end.json"
    start, end = state.load(absolute_file(start_path)), state.load(absolute_file(end_path))
    action = "review-fix"
    expected = {"schema_version": VERSION, "run_id": value["run_id"], "workflow": value["workflow"],
                "repo": repo, "phase_id": identifier, "action": action, "phase": "review-fix",
                "previous_state_path": str(previous_path), "previous_state_sha256": sha(previous_path),
                "round": previous.get("latest_review_round", 0)}
    for record, event, agent in ((start, "phase-start", previous.get("current_author_agent_id")),
                                 (end, "phase-end", recovery.get("new_author_agent_id"))):
        require(isinstance(record, dict) and record.get("event") == event and record.get("agent_id") == agent
                and all(record.get(key) == val for key, val in expected.items()),
                "Recovery phase records differ from immutable observed boundaries")
    require(end.get("status") == "passed" and end.get("start_sha256") == sha(start_path),
            "Recovery requires a completed phase with matching start hash")
    require(timestamp(previous["at"]) <= timestamp(start["at"]) <= timestamp(end["at"])
            <= datetime.now(timezone.utc), "Recovery phase timestamps invalid")
    handoff = {"capsule_path": recovery["capsule_path"], "new_agent_id": recovery["new_author_agent_id"]}
    current = previous.get("current_author_agent_id") or previous.get("original_agent_id")
    capsule_paths, author = capsule_handoff(contract_path, value, repo, {"capsule_handoff": handoff},
                                            previous, events[:-1], current, previous["source_fingerprint"])
    require(author == end.get("agent_id") and final["fingerprint"] == blocked["source_fingerprint"],
            "Recovery source differs from the blocked repair source")
    require(blocked.get("review_path") == previous.get("review_path")
            and blocked.get("review_fingerprint") == previous.get("review_fingerprint"),
            "Blocked state changed review context")
    result_capsule_path = absolute_file(recovery.get("result_capsule_path"))
    result_capsule = state.load(result_capsule_path)
    bound(value, repo, result_capsule)
    require(result_capsule.get("written_by") == author
            and result_capsule.get("source_fingerprint") == final["fingerprint"],
            "Recovery result capsule does not bind the completed repair source")
    result_manifest = absolute_file(result_capsule.get("manifest_path"))
    require(state.checked_manifest(result_manifest)["fingerprint"] == final["fingerprint"],
            "Recovery result capsule manifest differs from repaired source")
    return [str(path), str(start_path), str(end_path), str(blocked_path), str(previous_path),
            *capsule_paths, str(result_capsule_path), str(result_manifest)], handoff


def author_identity_recovery(contract_path, value, repo, request, events, final):
    """Recover author identity from a sealed earlier capsule when lifecycle metadata lagged it."""
    path = absolute_file(request.get("author_identity_recovery_path"))
    root = Path(contract_path).parent.resolve()
    require(path.resolve().is_relative_to(root), "Author-identity recovery must be run-local")
    recovery = state.load(path)
    bound(value, repo, recovery)
    require(recovery.get("kind") == "ship-author-identity-recovery-v1"
            and recovery.get("reason") == "prior capsule recovery did not advance current_author_agent_id"
            and isinstance(recovery.get("user_authorization"), str) and recovery["user_authorization"].strip(),
            "Invalid author-identity recovery declaration")
    require(events and events[-1][2].get("status") == "needs-fix", "Identity recovery requires needs-fix state")
    latest_path, latest = events[-1][1], events[-1][2]
    anchor_path = absolute_file(recovery.get("handoff_state_path"))
    require(anchor_path.resolve().is_relative_to(root), "Identity recovery anchor must be run-local")
    require(recovery.get("handoff_state_sha256") == sha(anchor_path), "Identity recovery anchor hash mismatch")
    anchor_matches = [(state_path, event) for _, state_path, event in events if state_path == anchor_path]
    require(len(anchor_matches) == 1 and anchor_matches[0][1].get("status") == "edited-unverified",
            "Identity recovery handoff state is not in history")
    anchor = anchor_matches[0][1]
    require(recovery.get("latest_state_path") == str(latest_path)
            and recovery.get("latest_state_sha256") == sha(latest_path), "Identity recovery latest state mismatch")
    capsule_handoff = anchor.get("capsule_handoff")
    require(isinstance(capsule_handoff, dict), "Identity recovery anchor has no capsule handoff")
    capsule_path = absolute_file(capsule_handoff.get("capsule_path"))
    require(str(capsule_path) == recovery.get("capsule_path"), "Identity recovery capsule mismatch")
    capsule = state.load(capsule_path)
    bound(value, repo, capsule)
    manifest_path = absolute_file(capsule.get("manifest_path"))
    require(capsule.get("written_by") == anchor.get("original_agent_id")
            and state.checked_manifest(manifest_path)["fingerprint"] == capsule.get("source_fingerprint"),
            "Identity recovery capsule does not prove its author/source binding")
    handoff_phase_id = recovery.get("handoff_phase_id")
    require(isinstance(handoff_phase_id, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", handoff_phase_id)
            and handoff_phase_id not in {".", ".."}, "Invalid identity recovery handoff phase ID")
    handoff_records = [state.load(root / "telemetry" / f"{handoff_phase_id}-{suffix}.json")
                       for suffix in ("start", "end")]
    handoff_previous_path = absolute_file(handoff_records[0].get("previous_state_path"))
    handoff_previous = next((event for _, event_path, event in events if event_path == handoff_previous_path), None)
    require(handoff_records[0].get("event") == "phase-start" and handoff_records[1].get("event") == "phase-end"
            and handoff_records[0].get("agent_id") == capsule.get("written_by")
            and handoff_records[1].get("agent_id") == capsule_handoff.get("new_agent_id")
            and handoff_previous is not None and handoff_previous.get("status") == "needs-fix"
            and capsule.get("source_fingerprint") == handoff_previous.get("source_fingerprint")
            and handoff_records[0].get("previous_state_sha256") == sha(handoff_previous_path)
            and handoff_records[1].get("previous_state_path") == str(handoff_previous_path)
            and handoff_records[1].get("previous_state_sha256") == sha(handoff_previous_path)
            and handoff_records[1].get("start_sha256") == sha(root / "telemetry" / f"{handoff_phase_id}-start.json")
            and handoff_records[1].get("status") == "passed", "Identity recovery handoff phase is invalid")
    author_capsule_path = absolute_file(recovery.get("author_capsule_path"))
    author_capsule = state.load(author_capsule_path)
    bound(value, repo, author_capsule)
    author_manifest = absolute_file(author_capsule.get("manifest_path"))
    require(author_capsule.get("written_by") == capsule_handoff.get("new_agent_id")
            and author_capsule.get("source_fingerprint") == anchor.get("source_fingerprint")
            and state.checked_manifest(author_manifest)["fingerprint"] == anchor.get("source_fingerprint"),
            "Identity recovery author capsule is invalid")
    result_capsule_path = absolute_file(recovery.get("result_capsule_path"))
    result_capsule = state.load(result_capsule_path)
    bound(value, repo, result_capsule)
    result_manifest = absolute_file(result_capsule.get("manifest_path"))
    require(result_capsule.get("written_by") == author_capsule.get("written_by")
            and result_capsule.get("source_fingerprint") == final["fingerprint"]
            and state.checked_manifest(result_manifest)["fingerprint"] == final["fingerprint"],
            "Identity recovery result capsule does not bind the repaired source")
    phase_id = recovery.get("phase_id")
    require(isinstance(phase_id, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", phase_id)
            and phase_id not in {".", ".."}, "Invalid identity recovery phase ID")
    phase_records = [state.load(root / "telemetry" / f"{phase_id}-{suffix}.json") for suffix in ("start", "end")]
    require(all(record.get("phase_id") == phase_id and record.get("agent_id") == author_capsule.get("written_by")
                and record.get("previous_state_path") == str(latest_path)
                and record.get("previous_state_sha256") == sha(latest_path)
                and record.get("action") == "review-fix" and record.get("round") == latest.get("latest_review_round")
                for record in phase_records), "Identity recovery does not match the current repair phase")
    require(phase_records[0].get("event") == "phase-start" and phase_records[1].get("event") == "phase-end"
            and phase_records[1].get("start_sha256") == sha(root / "telemetry" / f"{phase_id}-start.json")
            and phase_records[1].get("status") == "passed", "Identity recovery repair phase is not complete")
    require(request.get("repair_phase_id") == phase_id,
            "Identity recovery must be tied to the edited-unverified repair phase")
    require(recovery.get("current_author_agent_id") == author_capsule.get("written_by")
            and recovery.get("current_author_agent_id") != latest.get("current_author_agent_id"),
            "Identity recovery author does not differ from stale metadata")
    return str(path), recovery["current_author_agent_id"], [str(path), str(anchor_path), str(capsule_path),
                                                             str(manifest_path),
                                                             str(root / "telemetry" / f"{handoff_phase_id}-start.json"),
                                                             str(root / "telemetry" / f"{handoff_phase_id}-end.json"),
                                                             str(author_capsule_path), str(author_manifest), str(result_capsule_path),
                                                             str(result_manifest), *(str(p) for p in (root / "telemetry").glob(f"{phase_id}*.json"))]


def validate_review_deferral(contract_path, value, repo, events, path, final, slice_id=None, *, event_time=None):
    """Validate a user's decision against the immediately preceding review state."""
    require(events and events[-1][2].get("status") == "needs-fix", "Deferral requires needs-fix")
    previous_path, previous = events[-1][1:]
    require(previous.get("review_fix_count", 0) < previous.get("review_fix_limit", 3),
            "Deferral requires remaining review-fix budget")
    path = run_local_evidence_path(path, Path(contract_path).parent, value, "Review deferral")
    decision = state.load(path)
    bound(value, repo, decision)
    require(decision.get("workflow") == value["workflow"] and decision.get("slice_id") == slice_id,
            "Wrong deferral scope")
    require(decision.get("contract_sha256") == sha(contract_path) and decision.get("approved_by") == "user",
            "Deferral requires user approval and current contract")
    for field in ("approval_question", "user_authorization", "reason"):
        state.text(decision.get(field), "deferral " + field)
    require(timestamp(previous["at"]) <= timestamp(decision.get("approved_at"))
            <= (timestamp(event_time) if event_time else datetime.now(timezone.utc)),
            "Invalid deferral time")
    require(decision.get("previous_state_path") == str(previous_path)
            and decision.get("previous_state_sha256") == sha(previous_path), "Wrong deferral state")
    review_path = absolute_file(previous.get("review_path"), value)
    require(decision.get("review_path") == str(review_path) and decision.get("review_sha256") == sha(review_path)
            and decision.get("review_round") == previous.get("latest_review_round"), "Wrong deferral review")
    require(final["fingerprint"] == previous.get("source_fingerprint") == previous.get("review_fingerprint")
            and decision.get("source_fingerprint") == final["fingerprint"], "Deferral source changed")
    findings = state.load(review_path)["findings"]
    matches = [item for item in findings if item["id"] == decision.get("finding_id")]
    require(len(matches) == 1 and matches[0].get("severity") == "Suggestion",
            "Deferral requires one open Suggestion")
    for identifier in matches[0]["criterion_ids"]:
        criterion = spec(value, repo, identifier)
        require(criterion.get("mandatory") is False, "Deferral references a mandatory criterion or check")
    require(decision["finding_id"] not in previous.get("deferred_finding_ids", []),
            "Finding already deferred")
    return str(path), decision


def audit_review_deferral(contract_path, value, repo, events, index, slice_id=None):
    event = events[index][2]
    require(index > 0 and event.get("deferral_applied") is True, "Invalid deferral event")
    previous = events[index - 1][2]
    paths = event.get("review_deferral_paths")
    require(isinstance(paths, list) and len(paths) == len(previous.get("review_deferral_paths", [])) + 1
            and paths[:-1] == previous.get("review_deferral_paths", []), "Invalid deferral history")
    final = manifest(value, repo, event["source_manifest"])
    path, decision = validate_review_deferral(contract_path, value, repo, events[:index], paths[-1], final,
                                               slice_id, event_time=event["at"])
    require(event.get("artifact_hashes", {}).get(path) == sha(path), "Deferral is not sealed")
    ids = sorted([*previous.get("deferred_finding_ids", []), decision["finding_id"]])
    findings = state.load(previous["review_path"])["findings"]
    require(event.get("deferred_finding_ids") == ids and event.get("review_path") == previous.get("review_path")
            and event.get("review_fingerprint") == previous.get("review_fingerprint")
            and event.get("source_fingerprint") == previous.get("source_fingerprint")
            and event.get("status") == ("reviewed-with-findings" if set(ids) == {f["id"] for f in findings}
                                         else "needs-fix"), "Invalid deferral state")
    for key in ("scope", "source_scope", "baseline_dir", "base_manifest", "touched", "excludes"):
        require(event.get(key) == previous.get(key), "Deferral changed lifecycle context")


def deferral_history(events, value):
    current = events[-1][2] if events else {}
    active_paths = set(current.get("review_deferral_paths", []))
    records = []
    for _, _, event in events:
        if not event.get("deferral_applied"):
            continue
        path = event["review_deferral_paths"][-1]
        decision = state.load(absolute_file(path, value))
        records.append({"finding_id": decision["finding_id"], "reason": decision["reason"],
                        "review_round": decision["review_round"], "decision_path": path,
                        "active": path in active_paths})
    return records


def accept_review_findings(contract_path, value, repo, events, request, final, slice_id=None):
    require(len(events) >= 2 and events[-1][2].get("status") == "capped"
            and prior_lifecycle_event(events)[2].get("status") == "needs-fix", "Acceptance requires capped review findings")
    previous, reviewed = events[-1][2], prior_lifecycle_event(events)[2]
    require(previous.get("review_fix_count", 0) >= previous.get("review_fix_limit", 3),
            "Review budget is not exhausted")
    path = absolute_file(request.get("review_acceptance_path"), value)
    require(path.resolve().is_relative_to(Path(contract_path).parent.resolve()), "Acceptance must be run-local")
    decision = state.load(path)
    bound(value, repo, decision)
    require(decision.get("workflow") == value["workflow"] and decision.get("slice_id") == slice_id,
            "Wrong acceptance scope")
    require(decision.get("contract_sha256") == sha(contract_path) and decision.get("approved_by") == "user",
            "Acceptance requires user approval and current contract")
    state.text(decision.get("approval_question"), "approval question")
    state.text(decision.get("user_authorization"), "user authorization")
    require(timestamp(previous["at"]) <= timestamp(decision.get("approved_at")) <= datetime.now(timezone.utc),
            "Invalid acceptance time")
    require(decision.get("previous_state_path") == str(events[-1][1])
            and decision.get("previous_state_sha256") == sha(events[-1][1]), "Wrong acceptance state")
    review_path = absolute_file(reviewed.get("review_path"), value)
    require(decision.get("review_path") == str(review_path) and decision.get("review_sha256") == sha(review_path)
            and decision.get("review_round") == reviewed.get("latest_review_round"), "Wrong acceptance review")
    findings = state.load(review_path)["findings"]
    require(findings and decision.get("finding_ids") == sorted(f["id"] for f in findings),
            "Acceptance finding scope differs")
    require(final["fingerprint"] == previous["source_fingerprint"] == reviewed["review_fingerprint"]
            and decision.get("source_fingerprint") == final["fingerprint"], "Acceptance source changed")
    return str(path)


def transition(contract_path, repo, request_path, out):
    value = contract(contract_path)
    slicer.require_setup(state, Path(contract_path), value, read_policy(value))
    require_unreserved(value, contract_path, repo)
    require(repo in value["repos"], "Unknown transition repo")
    check_related_budgets(value, repo, contract_path)
    directory = Path(contract_path).parent / repo
    events = history(directory)
    previous = events[-1][2] if events else {}
    inherited_seals = {}
    for _, path, event in events:
        bound(value, repo, event)
        check_event_seals(value, repo, event, inherited_seals)
        inherited_seals = event.get("artifact_hashes", {})
    lineage = GateFixLineage(value, repo)
    budget_limit, applied_grants = review_budget(events, contract_path, value, repo, gate_lineage=lineage)
    request = state.load(absolute_file(request_path))
    require(isinstance(request, dict), "Transition request must be an object")
    pending = pending_repo_recovery(contract_path, value, repo, events)
    inputs = transition_inputs.validate_transition_input(
        contract_path, value, repo, previous, request, pending, require=require,
        has_bound_pre_review=has_bound_pre_review, stale_binding=stale_binding, validate_history=validate_history)
    status = inputs.status
    before = inputs.previous_status
    binding_recheck = inputs.binding_recheck
    sliced = inputs.sliced
    recovery_path = inputs.recovery_path
    policy = inputs.repair_phase_required
    source_anchor = next((event for _, _, event in reversed(events)
                          if event["status"] in {"implemented", "edited-unverified"}), None)
    recovery_anchor = (source_anchor if source_anchor and
                       (source_anchor.get("slice_repair_recovery_path") or
                        source_anchor.get("repo_repair_recovery_path")) else None)
    requirement_amendment_path = request.get("amendment_path")
    is_requirement_amendment = ("amendment_path" in request
                                and requirement_amendment_path != previous.get("amendment_path"))
    if "amendment_path" in request:
        require(before == status and status in {"ready", "blocked"},
                "Amendment registration requires an unchanged ready or blocked state")
        require(is_requirement_amendment, "Amendment registration must present a new amendment_path")
        require(set(request) <= {"status", "source_manifest", "scope_path", "source_scope_path", "baseline_dir",
                                 "preflight_path", "amendment_path", "reason"},
                "Amendment cannot change lifecycle fields")
        for field in ("scope_path", "source_scope_path", "baseline_dir", "preflight_path"):
            require(request.get(field, previous.get(field)) == previous.get(field),
                    "Amendment cannot change " + field)
        applied = requirement_amendment(value, contract_path, requirement_amendment_path, events[-1][1])
        change = applied["changes"][0]
        item = next(c for c in value["criteria"] if c["id"] == change["criterion_id"])
        item["requirement"] = change["new_requirement"]
        item["verification"] = change["new_verification"]
        if "new_environment" in change:
            item["environment"] = change["new_environment"]
        if "new_data_scope" in change:
            item["data_scope"] = change["new_data_scope"]
        value.setdefault("_amendments", []).append({"path": requirement_amendment_path,
                                                    "sha256": sha(requirement_amendment_path),
                                                    "criterion_id": change["criterion_id"]})
        value["_amendment"] = value["_amendments"][-1]
    grant_path = request.get("budget_grant_path")
    identity_correction = request.get("author_identity_recovery_path") is not None
    is_grant_transition = grant_path is not None
    valid_grant_transition = (is_grant_transition and (
        (before in {"needs-fix", "reviewed", "reviewed-with-findings", "gates-passed", "verified"} and status == before) or
        (before == "capped" and len(events) >= 2 and status == prior_lifecycle_event(events)[2].get("status"))))
    gate_correction = before == "gates-passed" and status == "gates-passed" and not is_grant_transition
    if gate_correction:
        state.text(request.get("gate_correction_reason"), "gate correction reason")
        require(request.get("gate_evidence_paths") and
                request["gate_evidence_paths"] != previous.get("gate_evidence_paths"),
                "Gate correction needs replacement evidence")
        require(not {"matrix_path", "assessment_path", "pre_review_evidence_paths"} & set(request),
                "Gate correction cannot replace other evidence")
    else:
        require("gate_correction_reason" not in request, "Gate correction reason requires gate correction")
    accepting = before == "capped" and status == "reviewed-with-findings"
    deferring = "review_deferral_path" in request
    if deferring:
        require(before == "needs-fix" and status in {"needs-fix", "reviewed-with-findings"}
                and not is_grant_transition, "Deferral requires a current needs-fix review")
        require(set(request) <= {"status", "source_manifest", "scope_path", "baseline_dir", "review_deferral_path"},
                "Deferral cannot change lifecycle context")
    require("review_acceptance_path" not in request or accepting, "Unexpected acceptance path")
    require(deferring or gate_correction or valid_grant_transition or accepting or is_requirement_amendment or identity_correction or binding_recheck
            or status in TERMINAL
            or status in TRANSITIONS.get(before, set()),
            f"Illegal transition: {before} -> {status}")
    require(not identity_correction or before == "needs-fix" and not is_grant_transition
            and request.get("action") == "review-fix"
            and not {"review_path", "capsule_handoff", "gate_evidence_paths", "assessment_path"} & set(request),
            "Author-identity recovery cannot modify review, source, or grant context")
    require(before != "capped" or valid_grant_transition or accepting,
            "Exhausted run needs an explicit user-approved budget grant")
    require(not is_grant_transition or status not in TERMINAL,
            "Grant application must resume a concrete review/plan-gap state")
    require(before is not None or status == "initialized", "Run must be initialized first")
    if before == "ready" and status == "pre-review-passed":
        require(value.get("from_review") is True, "Implementation must precede pre-review")
    expected_out = directory / f"state-{len(events) + 1}.json"
    require(Path(out).resolve() == expected_out.resolve(), "Transition output must be next immutable state")
    scope_path = request.get("scope_path", previous.get("scope_path"))
    scope = scope_input(scope_path, value)
    source_path = request.get("source_manifest")
    exclusions = previous.get("excludes", request.get("excludes", []))
    dependency_scope_path = request.get("source_scope_path", previous.get("source_scope_path", scope_path))
    dependency_scope = scope_input(dependency_scope_path, value)
    if request.get("repo_repair_recovery_path"):
        require(set(request) <= {"status", "action", "source_manifest", "scope_path", "source_scope_path",
                                 "baseline_dir", "repair_phase_id", "repo_repair_recovery_path", "applied_path",
                                 "capsule_handoff"}, "Repo partial repair cannot change lifecycle context")
        require(scope_path == previous.get("scope_path") and scope == previous.get("scope")
                and dependency_scope_path == previous.get("source_scope_path", previous.get("scope_path"))
                and dependency_scope == previous.get("source_scope", previous.get("scope"))
                and request.get("baseline_dir", previous.get("baseline_dir")) == previous.get("baseline_dir"),
                "Repo partial repair cannot change scope or baseline")
    require(set(previous.get("scope", [])) <= set(scope), "Touched scope must not shrink")
    final = fresh(value, repo, source_path, sorted(set(scope) | set(dependency_scope)), exclusions)
    if deferring:
        require(scope == previous["scope"] and dependency_scope == previous["source_scope"]
                and request.get("baseline_dir", previous.get("baseline_dir")) == previous.get("baseline_dir"),
                "Deferral cannot change scope or baseline")
        deferral_path, deferral = validate_review_deferral(contract_path, value, repo, events,
                                                            request["review_deferral_path"], final)
        deferred_ids = sorted([*previous.get("deferred_finding_ids", []), deferral["finding_id"]])
        review_ids = {finding["id"] for finding in state.load(previous["review_path"])["findings"]}
        require((set(deferred_ids) == review_ids) == (status == "reviewed-with-findings"),
                "Deferral status does not match remaining findings")
    if binding_recheck:
        require(scope == previous["scope"] and dependency_scope == previous["source_scope"]
                and state.same_source(final, event_manifest(value, repo, previous), repo_read_excludes(value, repo)),
                "Binding recheck cannot change repository source")
    if sliced and before == "needs-fix" and status in {"reviewed", "capped"}:
        previous_source = event_manifest(value, repo, previous)
        require(state.same_source(final, previous_source, value.get("read_excludes", {}).get(repo, [])),
                "Repo source changed since needs-fix. Record the repair or use slice repair recovery before continuing")
    if accepting:
        require(set(request) <= {"status", "source_manifest", "scope_path", "baseline_dir", "review_acceptance_path"},
                "Acceptance cannot change lifecycle context")
        require(scope == previous["scope"] and request.get("baseline_dir", previous.get("baseline_dir")) == previous.get("baseline_dir"),
                "Acceptance cannot change scope or baseline")
        acceptance_path = accept_review_findings(contract_path, value, repo, events, request, final)
    initial_path = previous.get("initial_manifest", source_path)
    initial = manifest(value, repo, initial_path)
    names = source_names(value, repo)
    review_base_seals = []
    if (value.get("original_review_base", {}).get("repo") == repo
            and (status == "initialized" or (events and set(scope) - set(events[0][2].get("scope", []))))):
        review_base_seals = successor_review_base(value, repo, contract_path, scope,
                                                  request.get("baseline_dir", previous.get("baseline_dir")),
                                                  startup=initial)
    if previous.get("scope_amendment_path"):
        require(request.get("scope_amendment_path", previous["scope_amendment_path"]) ==
                previous["scope_amendment_path"], "Cannot remove or replace scope amendment")
    amendment_path = request.get("scope_amendment_path", previous.get("scope_amendment_path"))
    amendment_seals = []
    if amendment_path:
        require(repo in value.get("slice_schedules", {}), "Scope amendment requires sliced repo")
        if previous.get("scope_amendment_path"):
            require(amendment_path == previous["scope_amendment_path"], "Cannot replace scope amendment")
        additions, amendment_seals = scope_amendment(contract_path, value, repo, amendment_path, events, initial)
        anchor = state.load(state.load(amendment_path)["previous_state_path"])
        require(set(scope) == set(anchor["scope"]) | set(additions), "Scope differs from approved amendment")
        require(dependency_scope == anchor["source_scope"] and exclusions == anchor["excludes"],
                "Scope amendment cannot change dependencies or exclusions")
        if not previous.get("scope_amendment_path"):
            require(events[-1][2]["status"] == "reviewed" and status == "edited-unverified" and
                    request.get("action") == "plan-gap", "Scope amendment requires reviewed plan-gap repair")
            require(str(events[-1][1]) == state.load(amendment_path)["previous_state_path"],
                    "Scope amendment anchor is not current")
            before_amendment = manifest(value, repo, anchor["source_manifest"])
            delta_paths = names.changed(before_amendment, final)
            require(delta_paths <= names.keys(additions), "Scope amendment changed unapproved source")
            gate_path = absolute_file(request.get("slice_gate_path"))
            gate = state.load(gate_path)
            bound(value, repo, gate)
            check_seals(gate["artifact_hashes"])
            require(gate.get("source_fingerprint") == final["fingerprint"] and
                    gate.get("scope_amendment_path") == str(amendment_path),
                    "Scope amendment needs its current slice gate")
            amendment_seals.append(str(gate_path))
    elif repo in value.get("slice_schedules", {}) and before in {"implemented", "pre-review-passed", "needs-fix", "reviewed", "gates-passed", "verified"}:
        require(set(scope) == set(previous["scope"]), "Sliced repo scope expansion requires amendment")
    changed = names.changed(initial, final)
    if not recovery_path:
        require(changed <= names.keys(scope), "Changes outside touched scope; resolve ownership first")
    if policy or recovery_anchor:
        certification = {"pre-review-passed", "needs-fix", "reviewed", "gates-passed", "verified"}
        if status == "implemented":
            require(not source_anchor and not any(event["status"] in certification for _, _, event in events),
                    "Source repairs cannot restart implementation; record edited-unverified")
        if status in certification:
            # A blocker/handoff may truthfully capture partially edited source, but must not
            # silently make that source the accepted implementation on unblock. Only initial
            # implementation or an explicitly recorded repair can advance this version anchor.
            anchor = event_manifest(value, repo, source_anchor) if source_anchor else initial
            require(state.same_source(final, anchor, names.read_excludes),
                    "Source changed without recorded repair; record edited-unverified with repair_phase_id "
                    "(or explicit from-review author_handoff)")
    sealed = [contract_path, source_path, request_path, *amendment_seals, *review_base_seals]
    if accepting:
        sealed.append(acceptance_path)
    if deferring:
        sealed.append(deferral_path)
    for applied in value.get("_amendments", []):
        sealed.append(applied["path"])
    if events:
        sealed.append(str(events[-1][1]))
    if value["workflow"] == "ship":
        sealed.append(value["approved_snapshot"])
    data = {**previous, **request, "schema_version": VERSION, "run_id": value["run_id"],
            "repo": repo, "sequence": len(events) + 1, "at": datetime.now(timezone.utc).isoformat(),
            "initial_manifest": initial_path, "scope_path": scope_path, "scope": scope,
            "source_scope_path": dependency_scope_path, "source_scope": dependency_scope,
            "excludes": exclusions, "source_fingerprint": final["fingerprint"]}
    if "repo_repair_recovery_path" not in request:
        data.pop("repo_repair_recovery_path", None)
    data.pop("fix_requirement_amendment_applied", None)
    data.pop("amendment_applied", None)
    if is_requirement_amendment:
        require(final["fingerprint"] == previous["source_fingerprint"] and scope == previous["scope"],
                "Amendment cannot change source or scope")
        data["amendment_path"] = requirement_amendment_path
        data["amendment_sha256"] = sha(requirement_amendment_path)
        data["amendment_applied"] = True
    data.pop("budget_grant", None)
    data.pop("budget_grant_applied", None)
    data.pop("deferral_applied", None)
    data.pop("review_deferral_path", None)
    if deferring:
        data["deferral_applied"] = True
        data["deferred_finding_ids"] = deferred_ids
        data["review_deferral_paths"] = [*previous.get("review_deferral_paths", []), deferral_path]
    data.pop("slice_repair_recovery_path", None)
    if recovery_path:
        require(scope == previous["scope"] and dependency_scope == previous["source_scope"],
                "Slice repair recovery requires the recorded repo and dependency scope")
        references, recovery_seals = slice_repair_recovery(
            contract_path, value, repo, events, recovery_path, source_path, final)
        require(changed <= names.keys(scope), "Changes outside touched scope; resolve ownership first")
        data["slice_repair_recovery_path"] = recovery_path
        data["slice_gate_path"] = references["slice_gate"]
        data["applied_path"] = references["applied"]
        sealed += recovery_seals
    if is_grant_transition:
        target, grant_summary = apply_budget_grant(
            contract_path, value, repo, request, events, previous, data, recovery_path, gate_lineage=lineage)
        require(status == target, "Grant transition status changed during validation")
        continuity = budget_continuity(value, repo, contract_path)
        base_limit = (continuity["effective_limit"] - continuity["used_passes"]) if continuity else REVIEW_FIX_BUDGET
        budget_limit = max(0, base_limit
                           + sum(item["additional_passes"] for item in applied_grants)
                           + grant_summary["additional_passes"]
                           - grant_summary.get("historical_used_passes", 0))
        applied_grants = [*applied_grants, grant_summary]
        data["budget_grant"] = grant_summary
        data["budget_grant_applied"] = True
        sealed.append(grant_path)
    data["review_fix_limit"] = budget_limit
    data["review_fix_grants"] = applied_grants
    data.pop("budget_grant_path", None)
    # Counters are derived from history, never accepted from caller input.
    # Set only once an implementer exists; earlier events must not carry a null author.
    current_author = previous.get("current_author_agent_id") or data.get("original_agent_id")
    if current_author:
        data["current_author_agent_id"] = current_author
    for key in ("review_fix_count", "gate_fix_count", "latest_review_round"):
        data[key] = previous.get(key, 0)
    if changed and not value.get("from_review"):
        baseline_dir = data.get("baseline_dir")
        require(isinstance(baseline_dir, str) and Path(baseline_dir).is_absolute(), "Missing first-touch baseline directory")
        delta = state.delta(value["repo_paths"][repo], baseline_dir, scope)
        if value.get("original_review_base", {}).get("repo") == repo:
            sealed += successor_review_base(value, repo, contract_path, scope, baseline_dir)
            review_initial = manifest(value, repo, value["original_review_base"]["initial_manifest"])
        else:
            review_initial = initial
        initial_files = names.files(review_initial["files"])
        for entry in delta["changes"]:
            require(entry["before"] == initial_files.get(names.key(entry["path"]), state.MISSING),
                    "First-touch baseline differs from run start; resolve concurrent edits")
    if status == "initialized":
        require(not events and not changed, "Initialization must precede implementation")
        validate_store_roots(value)
        if sliced and has_bound_pre_review(value, repo):
            checked_slice_schedule(value, repo, value["slice_schedules"][repo]["path"])
    if status in {"ready", "preflight-blocked"}:
        require(state.same_source(final, initial, names.read_excludes), "Preflight must precede source edits")
        pre, paths = preflight(value, repo, request.get("preflight_path"), initial)
        require((pre["status"] == "passed") == (status == "ready"), "Wrong preflight transition")
        sealed += paths
    if sliced and status in {"implemented", "pre-review-passed"}:
        gate_path = request.get("slice_gate_path", previous.get("slice_gate_path"))
        gate = state.load(absolute_file(gate_path))
        bound(value, repo, gate)
        require(gate.get("source_fingerprint") == final["fingerprint"],
                "Slice gate is stale; re-run slice-gate after any slice edit")
        check_seals(gate["artifact_hashes"])
        if value.get("_amendment"):
            require(gate.get("amendment_sha256") == value["_amendment"]["sha256"]
                    and gate.get("artifact_hashes", {}).get(value["_amendment"]["path"])
                    == value["_amendment"]["sha256"], "Slice gate predates amendment")
        sealed.append(gate_path)
        data["slice_gate_path"] = gate_path
        if status == "implemented":
            require(request.get("slice_authors") == gate["slice_authors"],
                    "slice_authors must equal the authors recorded by the accepted slices")
            sealed += check_slice_delivery(value, repo, gate_path)
        if recovery_anchor and recovery_anchor.get("slice_repair_recovery_path") and status == "pre-review-passed":
            if gate_path != recovery_anchor["slice_gate_path"]:
                schedule = value["slice_schedules"][repo]["path"]
                expected_gate = prepare_slice_gate(
                    contract_path, repo, schedule, initial_path, source_path, amendment_path)
                require(gate == expected_gate, "Replacement slice gate must certify current acceptance")
            for identifier, expected in gate["slices"].items():
                slice_events = history(directory / "slices" / identifier)
                require(slice_events and slice_events[-1][2]["status"] == "accepted"
                        and sha(slice_events[-1][1]) == expected,
                        f"Slice {identifier} changed after the recovery gate. Run slice-gate again")
    if status == "implemented":
        if policy and not value.get("from_review"):
            state.text(request.get("original_agent_id"), "original implementer agent ID")
        if before == "preflight-blocked":
            auth = state.load(absolute_file(request.get("code_only_authorization")))
            bound(value, repo, auth)
            state.text(auth.get("user_authorization"), "explicit code-only authorization")
            data["code_only"] = True
            sealed.append(request["code_only_authorization"])
        sealed += matrix(value, repo, request.get("matrix_path"), final)
    if binding_recheck:
        for key in ("deliverable_manifest_path", "pre_review_evidence_paths", "review_fingerprint",
                    "gate_evidence_paths", "assessment_path", "deferred_finding_ids", "review_deferral_paths"):
            data.pop(key, None)
    elif status == "edited-unverified":
        edit_context = repo_edits.RepoEditContext(
            contract_path=contract_path,
            value=value,
            repo=repo,
            request=request,
            events=events,
            previous=previous,
            final=final,
            data=data,
            budget_limit=budget_limit,
            lineage=lineage,
            pending=pending)
        edit_access = repo_edits.RepoEditAccess(
            require=require,
            validate_repo_partial_retry=validate_repo_partial_retry,
            phase_binding_recovery=phase_binding_recovery,
            author_identity_recovery=author_identity_recovery,
            repair_phase=repair_phase,
            capsule_handoff=capsule_handoff,
            applied_findings=applied_findings,
            sha=sha,
            absolute_file=absolute_file,
            validate_repo_finding_freshness=validate_repo_finding_freshness,
            gate_failure_proof=gate_failure_proof)
        edit_seals, recovery_path = repo_edits.apply_edit_transition(edit_context, access=edit_access,
                                                                     edit_actions=EDITS)
        sealed += edit_seals
    delivery = None
    if status == "pre-review-passed":
        check_paths = request.get("pre_review_evidence_paths")
        if recovery_anchor and isinstance(check_paths, list):
            require(not {sha(absolute_file(path)) for path in check_paths} & set(inherited_seals.values()),
                    "Slice repair recovery requires fresh repo pre-review check evidence")
        sealed += matrix(value, repo, request.get("matrix_path", previous.get("matrix_path")), final)
        delivery, paths = deliverable_binding(value, repo, data.get("deliverable_manifest_path"))
        sealed += paths
        sealed += check_slice_delivery(value, repo, data.get("slice_gate_path"), data.get("deliverable_manifest_path"))
        sealed += check_set(value, repo, "pre_review_checks", check_paths, final, delivery=delivery)
    if status in {"needs-fix", "reviewed"} and not is_grant_transition and not identity_correction and not deferring:
        data.pop("deferred_finding_ids", None)
        data.pop("review_deferral_paths", None)
        if recovery_anchor:
            require(sha(absolute_file(request.get("review_path"))) not in inherited_seals.values(),
                    "Slice repair recovery needs a fresh independent repo review")
        delivery, paths = deliverable_binding(value, repo, previous.get("deliverable_manifest_path"))
        sealed += paths + recheck_pre_review(value, repo, previous, final, delivery)
        sealed += check_slice_delivery(value, repo, data.get("slice_gate_path"), data.get("deliverable_manifest_path"))
        prior_paths = [e[2]["review_path"] for e in events
                       if e[2]["status"] in {"needs-fix", "reviewed"} and not e[2].get("budget_grant_applied")
                       and not e[2].get("deferral_applied") and not e[2].get("fix_requirement_amendment_applied")]
        sealed += successor_review_base(value, repo, contract_path, scope, data.get("baseline_dir"))
        result, paths = review(value, repo, request.get("review_path"), final, scope, prior_paths,
                               Path(contract_path).parent.resolve(), previous.get("artifact_hashes", {}))
        if value.get("original_review_base", {}).get("repo") == repo:
            sealed += successor_review_packet(value, repo, contract_path, scope, data["baseline_dir"], final, result)
        if delivery is not None:
            match_delivery_reference(result, delivery)
        require(result["round"] == data["latest_review_round"] + 1, "Review rounds must increase by one")
        require(bool(result["findings"]) == (status == "needs-fix"), "Findings/status mismatch")
        data["latest_review_round"] = result["round"]
        data["review_fingerprint"] = final["fingerprint"]
        sealed += paths
    if status in {"gates-passed", "verified"} or (accepting and has_bound_pre_review(value, repo)):
        delivery, paths = deliverable_binding(value, repo, previous.get("deliverable_manifest_path"))
        sealed += paths + recheck_pre_review(value, repo, previous, final, delivery)
        sealed += check_slice_delivery(value, repo, data.get("slice_gate_path"), data.get("deliverable_manifest_path"))
        require(review_source_matches(value, repo, previous, events, final), "Review is stale")
        accepted_review = state.load(absolute_file(data["review_path"], value))
        if delivery is not None:
            match_delivery_reference(accepted_review, delivery)
        require(not accepted_review["findings"] or data.get("review_acceptance_path") or
                {f["id"] for f in accepted_review["findings"]} == set(data.get("deferred_finding_ids", [])),
                "Review has open findings")
        if not accepting:
            sealed += check_set(value, repo, "required_gates", data.get("gate_evidence_paths"), final, delivery=delivery)
    if status == "verified":
        require(not data.get("code_only"), "Code-only authorization cannot certify completion")
        sealed += assessment(value, repo, request.get("assessment_path", data.get("assessment_path")), final, initial,
                             delivery=delivery)
    if status in TERMINAL:
        state.text(request.get("reason"), "blocker/handoff reason")
    data["gate_fix_budget"] = lineage.summary(data["gate_fix_count"])
    data["gate_fix_sources_sha256"] = lineage.source_hash()
    data["artifact_hashes"] = extend_seals(value, previous, sealed, delivery)
    if request.get("repo_repair_recovery_path"):
        paths, author, _ = validate_repo_partial_retry(contract_path, value, repo, events,
                                                       request["repo_repair_recovery_path"],
                                                       request["repair_phase_id"], final, request.get("applied_path"))
        require(author == data["current_author_agent_id"] and all(
            data["artifact_hashes"].get(p) == guarded_sha(p, value) for p in paths),
            "Repo partial repair artifacts changed during transition")
        fresh(value, repo, source_path, sorted(set(scope) | set(dependency_scope)), exclusions)
    if recovery_path:
        fresh(value, repo, source_path, sorted(set(scope) | set(dependency_scope)), exclusions)
    # Scope is intentionally mutable; the event captures its values, not a mutable-file seal.
    check_gate_sources_current(lineage.cache)
    if is_grant_transition:
        validate_history(contract_path, repo, _candidate=(data["sequence"], expected_out, data))
    state.write_once(out, data)
    return data


def require_run_local(value, root, paths):
    """A certificate must not seal mutable documents (stage status/handoff notes edited after completion)."""
    run_dir = Path(root).resolve()
    repo_roots = [Path(p).resolve() for p in value["repo_paths"].values()]
    for path in paths:
        resolved = Path(path).resolve()
        require(resolved.is_relative_to(run_dir) or any(resolved.is_relative_to(r) for r in repo_roots),
                f"Certificate seals a document outside the run directory: {path}; "
                "seal a run-local immutable snapshot instead")


def slice_matrix(value, repo, item, path, final):
    record = state.load(absolute_file(path, value))
    bound(value, repo, record)
    entries = record.get("rows")
    require(isinstance(entries, list), "Missing slice matrix rows")
    wanted = {(c["criterion_id"], c["part"]) for c in item["contributions"]}
    seen = {(e.get("criterion_id"), e.get("part")) for e in entries}
    require(len(seen) == len(entries) and wanted <= seen, "Slice matrix must cover every slice contribution once")
    sealed = [path]
    for entry in entries:
        require(entry.get("status") in {"verified", "unverified"}, "Invalid slice matrix status")
        for field in ("assertion", "reason"):
            state.text(entry.get(field), "slice matrix " + field)
        require(isinstance(entry.get("evidence_paths"), list), "Missing slice matrix evidence list")
        if entry["status"] == "verified":
            require(entry["evidence_paths"], "Verified slice row lacks proof")
        for evidence_path in entry["evidence_paths"]:
            evidence_status = state.load(absolute_file(evidence_path)).get("status")
            if entry["status"] == "verified":
                evidence_status = "passed"
            require(evidence_status in {"passed", "failed", "unverified"}, "Invalid evidence status")
            sealed += proof(value, repo, evidence_path, final, entry["criterion_id"], expected_status=evidence_status)
    return sealed


def integration_resume(value, repo, run, authorization, start, events, slice_id):
    """A human-bound partial-slice repair may resume a paused operation without rewriting it."""
    path = authorization.get("resume_authorization_path")
    if not path:
        return None, []
    path = absolute_file(path, value)
    require(path.resolve().is_relative_to(run), "Integration resume authorization must be run-local")
    require(authorization.get("resume_authorization_sha256") == sha(path), "Integration resume authorization changed")
    resume = state.load(path)
    bound(value, repo, resume)
    require(resume.get("slice_id") == slice_id, "Wrong integration resume slice")
    state.text(resume.get("user_authorization"), "human integration resume authorization")
    paused_path = absolute_file(resume.get("paused_state_path"), value)
    require(resume.get("paused_state_sha256") == sha(paused_path), "Wrong paused integration state")
    found = [event for _, p, event in events if str(p) == str(paused_path)]
    require(len(found) == 1 and found[0]["status"] == "edited-unverified"
            and found[0].get("action") == "integration-fix", "Resume needs a paused integration repair")
    paused = found[0]
    require(resume.get("author_agent_id") == paused["author_agent_id"], "Wrong integration resume author")
    prior_path = absolute_file(resume.get("superseded_checkpoint_path"), value)
    require(paused.get("integration_path") == str(prior_path)
            and resume.get("superseded_checkpoint_sha256") == sha(prior_path), "Wrong superseded checkpoint")
    prior = state.load(prior_path)
    prior_auth_path = absolute_file(prior.get("authorization_path"), value)
    require(prior.get("authorization_sha256") == sha(prior_auth_path), "Superseded authorization changed")
    prior_auth = state.load(prior_auth_path)
    require(all(authorization.get(key) == prior_auth.get(key) for key in
                ("starting_slices", "edit_paths", "recertify_slices", "partial_slices",
                 "contract_sha256", "schedule_sha256")), "Resume cannot change alignment permissions")
    require(resume.get("before_manifest") == paused["source_manifest"]
            and resume.get("before_manifest_sha256") == sha(guard_path(paused["source_manifest"], value)),
            "Resume must bind the paused source manifest")
    before = manifest(value, repo, paused["source_manifest"])
    permitted = resume.get("partial_repair_paths")
    require(isinstance(permitted, dict) and permitted, "Resume needs explicit partial repair paths")
    paths = set()
    for owner, names in permitted.items():
        require(owner != slice_id and not history(run / repo / "slices" / state.relative_path(owner), value),
                "Resume repair must belong to an unsubmitted partial slice")
        require(isinstance(names, list) and names and set(names) <= set(prior_auth.get("partial_slices", {}).get(owner, [])),
                "Resume repair exceeds the checkpointed partial paths")
        paths.update(names)
    names = source_names(value, repo)
    changed = names.changed(before, start, missing=state.MISSING)
    require(changed <= names.keys(paths), "Resume changed source outside the authorized partial repair")
    require(before["head"] == start["head"], "Integration resume HEAD changed")
    require(timestamp(paused["at"]) <= timestamp(resume.get("approved_at")) <=
            timestamp(authorization.get("approved_at")), "Invalid integration resume approval time")
    require(manifest(value, repo, authorization["start_manifest_path"])["fingerprint"] == start["fingerprint"],
            "Resume checkpoint must match the authorized repaired snapshot")
    return (str(paused_path), paused), [str(path), str(paused_path), str(prior_path),
                                      str(prior_auth_path), paused["source_manifest"]]


def integration_checkpoint(value, repo, contract_path, plan, items, slice_id, previous, events, request, final,
                           sibling_histories=None, *, verified=None):
    """Bind a sequential reopen to certified sibling versions, never a replacement base."""
    path = request.get("integration_path") or previous.get("integration_path")
    if not path:
        return set(), [], {}
    names = source_names(value, repo)
    path = absolute_file(path, value)
    run = Path(contract_path).parent.resolve()
    require(path.resolve().is_relative_to(run), "Integration checkpoint must be run-local")
    checkpoint = state.load(path)
    bound(value, repo, checkpoint)
    require(checkpoint.get("slice_id") == slice_id, "Wrong integration slice")
    require(checkpoint.get("schedule_sha256") == plan["schedule_sha256"]
            and checkpoint.get("contract_sha256") == sha(contract_path), "Wrong integration contract/schedule")
    state.text(checkpoint.get("user_authorization"), "integration authorization")
    authorization_path = absolute_file(checkpoint.get("authorization_path"), value)
    require(authorization_path.resolve().is_relative_to(run), "Integration authorization must be run-local")
    authorization = state.load(authorization_path)
    bound(value, repo, authorization)
    state.text(authorization.get("user_authorization"), "human integration authorization")
    require(checkpoint.get("authorization_sha256") == sha(authorization_path), "Integration authorization changed")
    require(authorization.get("contract_sha256") == sha(contract_path)
            and authorization.get("schedule_sha256") == plan["schedule_sha256"], "Foreign integration authorization")
    anchor = absolute_file(checkpoint.get("previous_state_path"), value)
    require(checkpoint.get("previous_state_sha256") == sha(anchor), "Wrong integration state binding")
    anchors = [event for _, event_path, event in events if str(event_path) == str(anchor)]
    require(len(anchors) == 1 and anchors[0]["status"] in {"accepted", "reviewed"},
            "Integration needs an existing reviewed/accepted anchor")
    anchored = anchors[0]
    original = authorization.get("starting_slices", {}).get(slice_id, {})
    require(original.get("author_agent_id") == anchored.get("author_agent_id")
            and any(str(event_path) == original.get("state_path")
                    and sha(event_path) == original.get("state_sha256") for _, event_path, _ in events),
            "Integration anchor is not descended from the authorized slice")
    mode = checkpoint.get("mode")
    require(mode in {"repair", "dependency-recheck"}, "Invalid integration mode")
    allowed = authorization.get("edit_paths", {}).get(slice_id, [])
    write_scope = items[slice_id]["write_scope"]
    require(isinstance(allowed, list) and all(in_scope(name, write_scope, names) for name in allowed),
            "Invalid authorized integration paths")
    if mode == "repair":
        require(allowed, "Slice has no authorized integration edits")
    else:
        require(slice_id in authorization.get("recertify_slices", []), "Dependency recheck is not authorized")
    require(checkpoint.get("author_agent_id") == anchored.get("author_agent_id")
            and request.get("author_agent_id", anchored["author_agent_id"]) == anchored["author_agent_id"],
            "Wrong integration author")
    start_path = absolute_file(checkpoint.get("start_manifest"), value)
    require(start_path.resolve().is_relative_to(run), "Integration manifest must be run-local")
    require(checkpoint.get("start_manifest_sha256") == sha(start_path), "Integration start manifest changed")
    start = manifest(value, repo, str(start_path))
    approved = timestamp(authorization.get("approved_at"))
    require(timestamp(anchored["at"]) <= approved <= timestamp(checkpoint.get("at")) <= datetime.now(timezone.utc),
            "Invalid integration authorization time")
    auth_start_path = absolute_file(authorization.get("start_manifest_path"), value)
    require(auth_start_path.resolve().is_relative_to(run), "Integration authorization snapshot must be run-local")
    require(authorization.get("start_manifest_sha256") == sha(auth_start_path),
            "Integration authorization snapshot changed")
    auth_start = manifest(value, repo, str(auth_start_path))
    anchored_source = manifest(value, repo, anchored["source_manifest"])
    require(auth_start["head"] == anchored_source["head"] == start["head"] == final["head"],
            "Integration HEAD changed")
    start_files, final_files = names.files(start["files"]), names.files(final["files"])
    spellings = names.spellings(start["files"].keys() | final["files"].keys() | set(anchored["touched"]))

    def target_path(name):
        return any(in_scope(path, write_scope, names) for path in spellings.get(name, {name}))

    changes = names.changed(start, final)
    own_changes = {name for name in changes if target_path(name)}
    require(names.changed(start, final, missing=state.MISSING) <= own_changes,
            "Integration foreign source changed outside target scope")
    resumed, resume_seals = integration_resume(value, repo, run, authorization, start, events, slice_id)
    if resumed is not None:
        prior_checkpoint = state.load(absolute_file(resumed[1]["integration_path"], value))
        require(all(checkpoint.get(key) == prior_checkpoint.get(key) for key in
                    ("previous_state_path", "previous_state_sha256", "author_agent_id", "slice_id", "mode")),
                "Resume cannot replace the original integration anchor")
    entering = previous.get("integration_path") != str(path) or previous.get("status") == "accepted"
    if entering:
        require((resumed is not None and resumed[0] == str(events[-1][1])) or str(anchor) == str(events[-1][1]),
                "Integration checkpoint must bind the immediately preceding state")
        require(all(event.get("integration_path") != str(path) for _, _, event in events),
                "Integration checkpoint already consumed")
        require((resumed is not None and mode == "repair" and request.get("status") == "pre-review-passed"
                 and request.get("action") == "integration-resume") or
                (resumed is None and mode == "repair" and request.get("status") == "edited-unverified"
                 and request.get("action") == "integration-fix") or
                (resumed is None and mode == "dependency-recheck" and request.get("status") == "pre-review-passed"
                 and request.get("action") == "dependency-recheck"),
                "Integration starts with its authorized repair or dependency recheck")
        origin = resumed[1] if resumed is not None else anchored
        origin_files = names.files(manifest(value, repo, origin["source_manifest"])["files"])
        for name in names.keys(anchored["touched"]):
            require(start_files.get(name, state.MISSING) == origin_files.get(name, state.MISSING),
                    "Integration start differs from the anchored slice source")
            if resumed is not None:
                require(final_files.get(name, state.MISSING) == start_files.get(name, state.MISSING),
                        "Integration resume cannot add target source edits")
    require(request.get("base_manifest", previous["base_manifest"]) == previous["base_manifest"],
            "Integration cannot replace the original slice base")
    require(set(request.get("touched", previous["touched"])) == set(previous["touched"]),
            "Integration checkpoint cannot expand the slice touched scope")
    require(own_changes <= names.keys(allowed) if mode == "repair" else not own_changes,
            "Source changed outside the authorized integration edits")
    foreign = set()
    sealed = [str(path), str(authorization_path), str(anchor), str(start_path), str(auth_start_path), *resume_seals]
    bindings = checkpoint.get("slice_states")
    require(isinstance(bindings, dict) and slice_id not in bindings, "Invalid integration sibling bindings")
    require(set(bindings) == set(authorization.get("starting_slices", {})) - {slice_id},
            "Integration checkpoint omits an authorized sibling binding")
    verified_bindings = {}
    for identifier, binding in bindings.items():
        require(identifier in items, "Unknown integration sibling")
        sibling_events = (history(run / repo / "slices" / identifier, value) if sibling_histories is None
                          else sibling_histories[identifier])
        require(sibling_events, "Integration sibling has no history")
        event_path, event = sibling_events[-1][1:]
        require(guard_path(binding["path"], value).resolve() == event_path.resolve()
                and binding["sha256"] == sha(event_path),
                "Integration sibling state changed")
        require(event.get("status") == "accepted", "Integration sibling is not accepted")
        verified_bindings[identifier] = binding
        inherited = {}
        for _, _, historical in sibling_events:
            bound(value, repo, historical)
            require(historical.get("slice_id") == identifier
                    and historical.get("schedule_sha256") == plan["schedule_sha256"], "Foreign sibling history")
            check_event_seals(value, repo, historical, inherited, verified=verified)
            inherited = historical.get("artifact_hashes", {})
        for name, recorded in event["accepted_files"].items():
            require(in_scope(name, items[identifier]["write_scope"], names), "Sibling path outside its approved scope")
            key = names.key(name)
            require(start_files.get(key, state.MISSING) == recorded,
                    "Integration sibling does not match its acceptance")
            require(final_files.get(key, state.MISSING) == recorded,
                    "Integration sibling source changed")
            foreign.add(key)
        sealed.append(str(event_path))
    partial = checkpoint.get("partial_slices", {})
    require(isinstance(partial, dict), "Invalid partial integration slices")
    authorized_partial = authorization.get("partial_slices", {})
    authorized_files = names.files(auth_start["files"])
    require(partial == authorized_partial, "Integration checkpoint omits authorized partial provenance")
    for identifier, paths in partial.items():
        require(identifier in items and identifier != slice_id and identifier not in bindings,
                "Invalid partial slice owner")
        require(not history(run / repo / "slices" / identifier, value), "Partial slice already has lifecycle history")
        require(isinstance(paths, list) and paths == authorized_partial.get(identifier),
                "Partial integration paths lack explicit authorization")
        for name in paths:
            require(in_scope(name, items[identifier]["write_scope"], names), "Partial path outside its approved scope")
            key = names.key(name)
            recorded = authorized_files.get(key, state.MISSING)
            require(recorded != state.MISSING, "Partial integration path missing from authorized snapshot")
            require(start_files.get(key) == recorded and final_files.get(key) == recorded,
                    "Partial integration source changed")
            foreign.add(key)
        sealed.append(authorization["start_manifest_path"])
    base = manifest(value, repo, anchored["base_manifest"])
    foreign_at_start = {name for name in names.changed(base, start) if not target_path(name)}
    require(foreign_at_start <= foreign, "Integration checkpoint omits foreign source provenance")
    return foreign, sealed, verified_bindings if entering else {}


def predecessor_provenance(value, repo, contract_path, items, slice_id, final, request):
    """First implementation may include source accepted by its dependencies, pinned to each accepted state."""
    bindings = request.get("predecessor_states")
    require(isinstance(bindings, dict) and bindings, "Predecessor provenance needs predecessor_states")
    require(set(bindings) == set(items[slice_id]["depends_on"]),
            "Predecessor provenance must bind every dependency exactly")
    run = Path(contract_path).parent.resolve()
    names = source_names(value, repo)
    final_files = names.files(final["files"])
    covered, sealed = {}, []
    for identifier in sorted(bindings):
        binding = bindings[identifier]
        require(isinstance(binding, dict) and set(binding) == {"path", "sha256"}, "Invalid predecessor binding")
        events = history(run / repo / "slices" / identifier)
        require(events, "Predecessor has no lifecycle history")
        event_path, event = events[-1][1:]
        require(Path(binding["path"]).resolve() == event_path.resolve() and binding["sha256"] == sha(event_path),
                "Predecessor state changed")
        bound(value, repo, event)
        require(event.get("status") == "accepted", "Predecessor is not accepted")
        for name, recorded in event["accepted_files"].items():
            require(in_scope(name, items[identifier]["write_scope"], names), "Predecessor path outside its approved scope")
            key = names.key(name)
            require(key not in covered or covered[key] == recorded, "Conflicting predecessor file states")
            covered[key] = recorded
        sealed.append(str(event_path))
    # Only paths whose current bytes equal the predecessor's accepted bytes are foreign-provenanced.
    matched = {name for name, recorded in covered.items()
               if final_files.get(name, state.MISSING) == recorded}
    return matched, sealed


def slice_transition(contract_path, repo, slice_id, schedule_path, request_path, out):
    """Advance one slice through its own bounded lifecycle (own review budget), sequentially.

    The repo lifecycle is unchanged: it starts after every slice is accepted (see slice_gate) and keeps its own
    final review/fix budget over the whole repo diff.
    """
    value = contract(contract_path)
    slicer.require_setup(state, Path(contract_path), value, read_policy(value))
    require_unreserved(value, contract_path, repo)
    repo_events = history(Path(contract_path).parent / repo, value)
    require(not pending_repo_recovery(contract_path, value, repo, repo_events),
            "A pending repo partial repair reserves this repo")
    schedule, plan = checked_slice_schedule(value, repo, schedule_path)
    items = {i["id"]: i for i in schedule["slices"]}
    require(slice_id in items, "Unknown slice")
    continuity = budget_continuity(value, repo, contract_path, slice_id)
    item = items[slice_id]
    directory = Path(contract_path).parent / repo / "slices" / slice_id
    events = history(directory) if directory.is_dir() else []
    previous = events[-1][2] if events else {}
    inherited_seals = {}
    for _, _, event in events:
        bound(value, repo, event)
        require(event.get("slice_id") == slice_id and event.get("schedule_sha256") == plan["schedule_sha256"],
                "Slice history belongs to a different slice or schedule")
        check_event_seals(value, repo, event, inherited_seals)
        inherited_seals = event.get("artifact_hashes", {})
    request = state.load(absolute_file(request_path))
    require(isinstance(request, dict), "Slice request must be an object")
    inputs = transition_inputs.validate_slice_transition_input(
        value, repo, item, previous, request, require=require,
        has_bound_pre_review=has_bound_pre_review, stale_binding=stale_binding)
    status = inputs.status
    before = inputs.previous_status
    binding_recheck = inputs.binding_recheck
    accepting = inputs.accepting
    deferring = inputs.deferring
    continuation_path = request.get("continuation_path")
    continuation_limit = None
    if continuation_path:
        require(before == "capped" and status == "needs-fix", "Continuation requires capped -> needs-fix")
        auth_path = absolute_file(continuation_path)
        require(auth_path.resolve().is_relative_to(Path(contract_path).parent.resolve()),
                "Continuation authorization must be run-local")
        auth = state.load(auth_path)
        bound(value, repo, auth)
        require(auth.get("slice_id") == slice_id, "Wrong continuation slice")
        state.text(auth.get("user_authorization"), "human continuation authorization")
        require(auth.get("previous_state_path") == str(events[-1][1])
                and auth.get("previous_state_sha256") == sha(events[-1][1]), "Wrong continuation state binding")
        require(timestamp(previous["at"]) <= timestamp(auth.get("approved_at")) <= datetime.now(timezone.utc),
                "Invalid continuation approval timestamp")
        extra = auth.get("additional_passes")
        require(type(extra) is int and extra > 0, "Continuation needs positive integer additional_passes")
        require(auth.get("author_agent_id") == previous.get("author_agent_id"), "Wrong continuation author")
        open_ids = {f["id"] for f in state.load(absolute_file(previous.get("review_path")))["findings"]}
        require(set(auth.get("finding_ids", [])) == open_ids, "Continuation finding scope differs")
        require(all(e.get("continuation_path") != str(auth_path) for _, _, e in events),
                "Continuation authorization already consumed")
        require(request.get("review_path", previous.get("review_path")) == previous.get("review_path"),
                "Continuation cannot replace the current review")
        require(request.get("author_agent_id", previous.get("author_agent_id")) == previous.get("author_agent_id"),
                "Continuation cannot replace the author")
        continuation_limit = max(previous.get("review_fix_limit", SLICE_REVIEW_FIX_BUDGET),
                                 previous.get("review_fix_count", 0)) + extra
    dependency_recheck = (before == "accepted" and status == "pre-review-passed"
                          and request.get("action") == "dependency-recheck" and request.get("integration_path"))
    if status in {"blocked", "capped"}:
        require(events, "Nothing to block yet")
        state.text(request.get("reason"), "blocker reason")
    elif continuation_limit is None and not dependency_recheck and not accepting and not binding_recheck and not deferring:
        require(status in SLICE_TRANSITIONS.get(before, set()), f"Illegal slice transition: {before} -> {status}")
    require(before not in {"blocked", "capped"} or continuation_limit is not None or accepting,
            "Exhausted slice needs explicit human continuation")
    expected_out = directory / f"state-{len(events) + 1}.json"
    require(Path(out).resolve() == expected_out.resolve(), "Slice transition output must be next immutable state")
    names = source_names(value, repo)
    group = next(g for g in plan["groups"] if slice_id in g)
    barrier_path = request.get("batch_barrier_path") or previous.get("batch_barrier_path")
    siblings = set()
    if len(group) > 1:
        barrier = state.load(absolute_file(barrier_path))
        bound(value, repo, barrier)
        check_seals(barrier["artifact_hashes"])
        require(barrier["status"] == "closed" and sorted(barrier["members"]) == sorted(group),
                "A parallel group needs a closed barrier for exactly this group")
        require(barrier["results"][slice_id] == "passed", "This slice's writer did not finish passed")
        require(request.get("base_manifest", barrier["base_manifest"]) == barrier["base_manifest"],
                "A batch member's base is the batch start manifest")
        request.setdefault("base_manifest", barrier["base_manifest"])
        if status == "implemented":
            require(names.keys(request.get("touched", [])) == names.keys(barrier["owned"][slice_id]),
                    "Touched files must equal what the barrier attributed to this slice")
        for other, paths in barrier["owned"].items():
            if other != slice_id:
                siblings |= set(paths)
    base_path = request.get("base_manifest") or previous.get("base_manifest")
    base = manifest(value, repo, base_path)
    touched = sorted(set(previous.get("touched", [])) | set(request.get("touched", [])))
    require(set(previous.get("touched", [])) <= set(touched), "Slice touched files must not shrink")
    outside = [p for p in touched if not in_scope(p, item["write_scope"], names)]
    require(not outside, "Touched file outside slice write_scope: " + ", ".join(outside))
    carry_seals = []
    if (status == "implemented" and not events and value.get("original_review_base", {}).get("repo") == repo
            and not any(entry.get("repo") == repo and entry.get("slice_id") is None
                        for entry in value.get("budget_continuity", []))):
        carry_seals, owners, changed_paths = slice_only_review_base(
            value, repo, contract_path, touched, value["original_review_base"]["first_touch_baseline"],
            startup=base, slice_id=slice_id)
        missing = {path for path in changed_paths if owners[path] == slice_id} - names.keys(touched)
        require(not missing, "Slice omits predecessor changes: " + ", ".join(sorted(missing)))
    final = fresh(value, repo, request.get("source_manifest"), touched)
    if deferring:
        require(touched == previous["touched"] and base_path == previous["base_manifest"],
                "Deferral cannot change slice scope or base")
        deferral_path, deferral = validate_review_deferral(contract_path, value, repo, events,
                                                            request["review_deferral_path"], final, slice_id)
        deferred_ids = sorted([*previous.get("deferred_finding_ids", []), deferral["finding_id"]])
        review_ids = {finding["id"] for finding in state.load(previous["review_path"])["findings"]}
        require((set(deferred_ids) == review_ids) == (status == "reviewed-with-findings"),
                "Deferral status does not match remaining findings")
    if binding_recheck:
        require(touched == previous["touched"] and base_path == previous["base_manifest"]
                and state.same_source(final, event_manifest(value, repo, previous), repo_read_excludes(value, repo)),
                "Binding recheck cannot change slice scope, base, or source")
    if accepting:
        require(set(request) <= {"status", "source_manifest", "base_manifest", "touched", "review_acceptance_path"},
                "Acceptance cannot change slice context")
        require(touched == previous["touched"] and base_path == previous["base_manifest"],
                "Acceptance cannot change slice scope or base")
        acceptance_path = accept_review_findings(contract_path, value, repo, events, request, final, slice_id)
    if continuation_limit is not None:
        require(final["fingerprint"] == previous["source_fingerprint"], "Continuation source must be unchanged")
        require(touched == previous["touched"] and base_path == previous["base_manifest"],
                "Continuation cannot change source scope or base")
    foreign, integration_seals, new_bindings = integration_checkpoint(
        value, repo, contract_path, plan, items, slice_id, previous, events, request, final)
    final_files = names.files(final["files"])
    require(not dependency_recheck or integration_seals, "Dependency recheck needs integration authorization")
    if dependency_recheck:
        require(all(final_files.get(names.key(name), state.MISSING) == recorded
                    for name, recorded in previous["accepted_files"].items()),
                "Dependency recheck cannot change this slice's source")
    bound_predecessors = previous.get("predecessor_states")
    if "predecessor_states" in request:
        require(status == "implemented" and not events,
                "Predecessor provenance only accompanies the first implementation")
        bound_predecessors = request["predecessor_states"]
    if bound_predecessors is not None and new_bindings:
        bound_predecessors = {identifier: new_bindings.get(identifier, binding)
                              for identifier, binding in bound_predecessors.items()}
    if integration_seals:
        require(set(items[slice_id]["depends_on"]) <= accepted_slices(
            contract_path, repo, set(items[slice_id]["depends_on"])),
            "Slice predecessors need current source and dependency acceptance")
    predecessor, predecessor_seals = set(), []
    if bound_predecessors is not None:
        predecessor, predecessor_seals = predecessor_provenance(
            value, repo, contract_path, items, slice_id, final, {"predecessor_states": bound_predecessors})
    changed = names.changed(base, final)
    unowned = changed - names.keys(touched) - names.keys(siblings) - foreign - predecessor
    require(not unowned,
            "Changes outside the slice's declared touched files: "
            + ", ".join(sorted(unowned)))
    data = {**previous, **request, "schema_version": VERSION, "run_id": value["run_id"], "repo": repo,
            "slice_id": slice_id, "sequence": len(events) + 1, "at": datetime.now(timezone.utc).isoformat(),
            "schedule_sha256": plan["schedule_sha256"], "base_manifest": base_path, "touched": touched,
            "batch_barrier_path": barrier_path,
            "source_fingerprint": final["fingerprint"]}
    data.pop("deferral_applied", None)
    data.pop("review_deferral_path", None)
    if deferring:
        data["deferral_applied"] = True
        data["deferred_finding_ids"] = deferred_ids
        data["review_deferral_paths"] = [*previous.get("review_deferral_paths", []), deferral_path]
    if bound_predecessors is not None:
        data["predecessor_states"] = bound_predecessors
    if integration_seals:
        data["integration_path"] = integration_seals[0]
    for key in ("review_fix_count", "latest_review_round"):
        data[key] = previous.get(key, 0)
    if not events and continuity:
        data["review_fix_limit"] = continuity["effective_limit"] - continuity["used_passes"]
        data["historical_used_passes"] = continuity["used_passes"]
    data["is_continuation"] = continuation_limit is not None
    if continuation_limit is not None:
        data["review_fix_limit"] = continuation_limit
    sealed = [contract_path, request.get("source_manifest"), request_path, base_path, *carry_seals, *integration_seals,
              *predecessor_seals]
    for applied in value.get("_amendments", []):
        sealed.append(applied["path"])
    if value.get("_amendment"):
        data["amendment_sha256"] = value["_amendment"]["sha256"]
    if continuation_limit is not None:
        sealed.append(continuation_path)
    if accepting:
        sealed.append(acceptance_path)
    if deferring:
        sealed.append(deferral_path)
    if events:
        sealed.append(str(events[-1][1]))
    if status == "implemented":
        require(set(item["depends_on"]) <= accepted_slices(contract_path, repo, set(item["depends_on"])),
                "Slice predecessors are not accepted")
        state.text(request.get("author_agent_id"), "slice author agent ID")
        data["author_agent_id"] = request["author_agent_id"]
        sealed += slice_matrix(value, repo, item, request.get("matrix_path"), final)
    elif status not in {"blocked", "capped"}:
        data["author_agent_id"] = previous["author_agent_id"]
    if binding_recheck:
        for key in ("deliverable_manifest_path", "pre_review_evidence_paths", "review_fingerprint",
                    "deferred_finding_ids", "review_deferral_paths"):
            data.pop(key, None)
    elif status == "edited-unverified":
        data.pop("review_acceptance_path", None)
        data.pop("deferred_finding_ids", None)
        data.pop("review_deferral_paths", None)
        action = request.get("action")
        require(action in {"review-fix", "integration-fix"}, "Missing slice edit cause")
        paths, new_author = (capsule_handoff(contract_path, value, repo, request, previous, events,
                                             previous["author_agent_id"], previous["source_fingerprint"], slice_id)
                             if request.get("capsule_handoff") is not None else ([], None))
        sealed += paths
        if new_author:
            data["author_agent_id"] = new_author
        else:
            require(request.get("author_agent_id", data["author_agent_id"]) == previous["author_agent_id"],
                    "Slice repair must go to the slice author; replacement needs a human-approved handoff")
        if action == "review-fix":
            require(before == "needs-fix" and previous.get("review_path"), "Slice review fix needs findings")
            require(data["review_fix_count"] < data.get("review_fix_limit", SLICE_REVIEW_FIX_BUDGET),
                    "Slice review-fix budget exhausted")
            if request.get("repair_phase_id") is not None:
                identifier = request["repair_phase_id"]
                require(isinstance(identifier, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", identifier)
                        and identifier not in {".", ".."}, "Invalid slice repair phase ID")
                directory = Path(contract_path).parent / "telemetry"
                paths = [directory / f"{identifier}-{suffix}.json" for suffix in ("start", "end")]
                start, end = [state.load(absolute_file(path)) for path in paths]
                expected = {"schema_version": VERSION, "run_id": value["run_id"], "workflow": value["workflow"],
                            "repo": repo, "slice_id": slice_id, "phase_id": identifier, "phase": "review-fix",
                            "action": action, "previous_state_path": str(events[-1][1]),
                            "previous_state_sha256": sha(events[-1][1]), "round": previous["latest_review_round"]}
                require(all(all(boundary.get(key) == val for key, val in expected.items())
                            for boundary in (start, end)) and start.get("event") == "phase-start"
                        and end.get("event") == "phase-end" and end.get("start_sha256") == sha(paths[0])
                        and end.get("status") in {"passed", "failed", "blocked", "interrupted"}
                        and timestamp(previous["at"]) <= timestamp(start["at"]) <= timestamp(end["at"])
                        <= datetime.now(timezone.utc), "Slice repair phase binding mismatch")
                require(start.get("agent_id") == previous["author_agent_id"]
                        and end.get("agent_id") == (new_author or previous["author_agent_id"]),
                        "Slice repair phase author mismatch")
                require(not any(event.get("repair_phase_id") == identifier for _, _, event in events),
                        "Slice repair phase already used")
                prior_boundaries = start.get("prior_repair_boundaries", {})
                require(isinstance(prior_boundaries, dict), "Invalid prior repair boundary bindings")
                for path, expected_hash in prior_boundaries.items():
                    boundary = absolute_file(path, value)
                    require(boundary.parent == directory and guarded_sha(boundary, value) == expected_hash,
                            "Prior repair boundary changed")
                sealed += [str(path) for path in paths] + list(prior_boundaries)
                if start.get("repair_recovery_path"):
                    recovery_path = run_local_evidence_path(start["repair_recovery_path"], Path(contract_path).parent,
                                                            value, "Partial repair recovery")
                    require(guarded_sha(recovery_path, value) == start.get("repair_recovery_sha256"),
                            "Partial repair recovery changed")
                    sealed.append(str(recovery_path))
                    recovery = guarded_load(recovery_path, value)
                    partial_id = recovery.get("phase_id")
                    require(isinstance(partial_id, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", partial_id)
                            and partial_id not in {".", ".."}, "Invalid partial repair phase ID")
                    partial_end = guarded_load(absolute_file(directory / f"{partial_id}-end.json", value), value)
                    checkpoint = run_local_evidence_path(partial_end.get("checkpoint_path"), Path(contract_path).parent,
                                                         value, "Partial repair checkpoint")
                    require(guarded_sha(checkpoint, value) == partial_end.get("checkpoint_sha256"),
                            "Partial repair checkpoint changed")
                    sealed.append(str(checkpoint))
                for path in prior_boundaries:
                    prior = guarded_load(path, value)
                    if prior.get("event") != "phase-start" or not prior.get("repair_recovery_path"):
                        continue
                    recovery_path = run_local_evidence_path(prior["repair_recovery_path"], Path(contract_path).parent,
                                                            value, "Partial repair recovery")
                    require(guarded_sha(recovery_path, value) == prior.get("repair_recovery_sha256"),
                            "Prior partial repair recovery changed")
                    recovery = guarded_load(recovery_path, value)
                    partial_id = recovery.get("phase_id")
                    require(isinstance(partial_id, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", partial_id)
                            and partial_id not in {".", ".."}, "Invalid partial repair phase ID")
                    partial_end = guarded_load(absolute_file(directory / f"{partial_id}-end.json", value), value)
                    checkpoint = run_local_evidence_path(partial_end.get("checkpoint_path"), Path(contract_path).parent,
                                                         value, "Partial repair checkpoint")
                    require(guarded_sha(checkpoint, value) == partial_end.get("checkpoint_sha256"),
                            "Prior partial repair checkpoint changed")
                    sealed += [str(recovery_path), str(checkpoint)]
            data["review_fix_count"] += 1
            applied_path = request.get("applied_path")
            result = state.load(absolute_file(applied_path))
            bound(value, repo, result)
            findings = state.load(previous["review_path"])
            state.applied(result, findings)
            require(set(previous.get("deferred_finding_ids", [])) <= {f["id"] for f in result["skipped"]},
                    "Deferred findings must be recorded as skipped")
            for entry in result["applied"]:
                original = next(f for f in findings["findings"] if f["id"] == entry["id"])
                require(entry.get("verification_kind") == original["verification_kind"], "Applied kind mismatch")
                require(entry.get("evidence_paths"), "Applied finding needs evidence")
                for p in entry["evidence_paths"]:
                    sealed += finding_proof(value, repo, p, final, entry["id"], original["verification_kind"])
            sealed.append(applied_path)
        else:
            require(before in {"accepted", "reviewed"}, "Integration fix applies to a reviewed or accepted slice")
        for key in ("accepted_files", "dependency_states", "review_fingerprint"):
            data.pop(key, None)
    delivery = None
    if status == "pre-review-passed":
        sealed += slice_matrix(value, repo, item, request.get("matrix_path", previous.get("matrix_path")), final)
        delivery, paths = deliverable_binding(value, repo, data.get("deliverable_manifest_path"), slice_item=item)
        sealed += paths + check_set(value, repo, "pre_review_checks", request.get("pre_review_evidence_paths"),
                                    final, delivery=delivery)
    if status in {"needs-fix", "reviewed"} and continuation_limit is None and not deferring:
        data.pop("deferred_finding_ids", None)
        data.pop("review_deferral_paths", None)
        delivery, paths = deliverable_binding(value, repo, previous.get("deliverable_manifest_path"), slice_item=item)
        sealed += paths + recheck_pre_review(value, repo, previous, final, delivery)
        prior_paths = [e[2]["review_path"] for e in events
                       if e[2]["status"] in {"needs-fix", "reviewed"} and not e[2].get("is_continuation")
                       and not e[2].get("deferral_applied")]
        result, paths = review(value, repo, request.get("review_path"), final, touched, prior_paths,
                               Path(contract_path).parent.resolve(), previous.get("artifact_hashes", {}))
        if delivery is not None:
            match_delivery_reference(result, delivery)
        contributions = {c["criterion_id"] for c in item["contributions"]}
        for applied in value.get("_amendments", []):
            if applied["criterion_id"] not in contributions:
                continue
            require(result.get("amendment_sha256") in requirement_amendment_suffix(value, applied["criterion_id"]),
                    "Slice review must assess the amended requirement")
        require(result["round"] == data["latest_review_round"] + 1, "Slice review rounds must increase by one")
        require(bool(result["findings"]) == (status == "needs-fix"), "Findings/status mismatch")
        data["latest_review_round"] = result["round"]
        data["review_fingerprint"] = final["fingerprint"]
        sealed += paths
    if status == "accepted" or (accepting and has_bound_pre_review(value, repo)):
        delivery, paths = deliverable_binding(value, repo, previous.get("deliverable_manifest_path"), slice_item=item)
        sealed += paths + recheck_pre_review(value, repo, previous, final, delivery)
        require(review_source_matches(value, repo, previous, events, final), "Slice review is stale")
        accepted_review = state.load(absolute_file(previous["review_path"]))
        if delivery is not None:
            match_delivery_reference(accepted_review, delivery)
        if not accepting:
            require(not accepted_review["findings"] or previous.get("review_acceptance_path") or
                    {f["id"] for f in accepted_review["findings"]} == set(previous.get("deferred_finding_ids", [])),
                    "Slice review has open findings")
    if status == "accepted":
        contributions = {c["criterion_id"] for c in item["contributions"]}
        for applied in value.get("_amendments", []):
            if applied["criterion_id"] not in contributions:
                continue
            require(accepted_review.get("amendment_sha256") in requirement_amendment_suffix(value, applied["criterion_id"]),
                    "Slice acceptance requires review of amended requirement")
        data["accepted_files"] = {p: final_files.get(names.key(p), state.MISSING) for p in touched}
        data["dependency_states"] = {}
        require(set(item["depends_on"]) <= accepted_slices(contract_path, repo, set(item["depends_on"])),
                "Slice predecessors need current source and dependency acceptance")
        for dep in item["depends_on"]:
            dep_events = history(Path(contract_path).parent / repo / "slices" / dep)
            require(dep_events and dep_events[-1][2]["status"] == "accepted", f"Predecessor not accepted: {dep}")
            data["dependency_states"][dep] = sha(dep_events[-1][1])
    data["artifact_hashes"] = extend_seals(value, previous, [p for p in sealed if p], delivery)
    state.write_once(out, data)
    return data


def check_accepted_delivery(value, repo, item, event):
    delivery, paths = deliverable_binding(value, repo, event.get("deliverable_manifest_path"), slice_item=item)
    paths += recheck_pre_review(value, repo, event, event_manifest(value, repo, event), delivery)
    seals = event.get("artifact_hashes", {})
    require(all(seals.get(path) == sha(absolute_file(path, value)) for path in paths),
            "Slice acceptance is missing a current artifact seal")
    if delivery is not None:
        match_delivery_reference(state.load(absolute_file(event["review_path"], value)), delivery)
    return paths


def check_slice_delivery(value, repo, gate_path, manifest_path=None):
    declaration = value.get("slice_schedules", {}).get(repo)
    if declaration is None or not has_bound_pre_review(value, repo):
        return []
    schedule, plan = checked_slice_schedule(value, repo, declaration["path"])
    gate_path = run_local_path(value, gate_path, file=True)
    gate = state.load(gate_path)
    bound(value, repo, gate)
    require(gate.get("schedule_sha256") == plan["schedule_sha256"], "Slice gate has the wrong schedule")
    require(set(gate.get("slices", {})) == {item["id"] for item in schedule["slices"]}, "Slice gate omits slices")
    rows = {} if manifest_path is None else {
        row["id"]: row for row in state.load(run_local_path(value, manifest_path, file=True))["deliverables"]}
    sealed = [str(gate_path)]
    for item in schedule["slices"]:
        identifier = item["id"]
        events = history(Path(value["_contract_path"]).parent / repo / "slices" / identifier, value)
        require(events and events[-1][2]["status"] == "accepted", f"Slice not accepted: {identifier}")
        _, path, event = events[-1]
        require(gate["slices"][identifier] == sha(path) == gate["artifact_hashes"].get(str(path)),
                f"Slice {identifier} changed after slice-gate; run slice-gate again")
        require(event.get("schedule_sha256") == plan["schedule_sha256"] and event.get("slice_id") == identifier,
                "Slice state has the wrong schedule or scope")
        sealed += [str(path), *check_accepted_delivery(value, repo, item, event)]
        for dep, expected in event["dependency_states"].items():
            require(gate["slices"].get(dep) == expected, f"Slice {identifier} has a stale predecessor")
        if rows and event.get("deliverable_manifest_path"):
            recorded = state.load(run_local_path(value, event["deliverable_manifest_path"], file=True))
            for row in recorded["deliverables"]:
                require(row["id"] in rows and {k: v for k, v in row.items() if k != "snapshot"}
                        == {k: v for k, v in rows[row["id"]].items() if k != "snapshot"},
                        f"Repo deliverable differs from accepted slice {identifier}: {row['id']}")
    return sealed


def delivery_status(value, repo, event, *, slice_item=None, recheck=True):
    entries = value.get("deliverables", {}).get(repo, [])
    if not entries:
        return []
    current = event or {}
    path = current.get("deliverable_manifest_path")
    selected, _ = deliverable_selection(value, repo, slice_item)
    due = {entry["id"] for entry in selected}
    result = {entry["id"]: {"id": entry["id"], "path": entry["path"],
                            "required_at": delivery_scope(entry), "status": "pending"} for entry in entries}
    if not path:
        return list(result.values())
    try:
        path = str(run_local_path(value, path, file=True))
        reference = artifact_reference(path)
        require(current.get("artifact_hashes", {}).get(path) == reference["sha256"], "Deliverable manifest seal changed")
        _, rows = read_deliverable_manifest(value, repo, path, slice_item=slice_item)
    except (ValueError, OSError, TypeError, KeyError) as error:
        for identifier in due:
            result[identifier].update(status="stale", error=str(error))
        return list(result.values())
    for entry, version in rows:
        row = result[entry["id"]]
        row.update(status="verified", manifest=reference,
                   version={key: val for key, val in version.items() if key != "id"})
        if recheck:
            try:
                validate_deliverable_row(value, entry, version)
            except (ValueError, OSError, TypeError, KeyError) as error:
                row.update(status="stale", error=str(error))
    return list(result.values())


def check_input_status(value, repo, event):
    result = []
    paths = [*event.get("pre_review_evidence_paths", []), *event.get("gate_evidence_paths", [])]
    if event.get("assessment_path"):
        report = state.load(absolute_file(event["assessment_path"], value))
        paths.extend(path for row in report["criteria"] for path in row["evidence_paths"])
    for path in dict.fromkeys(paths):
        record = state.load(absolute_file(path, value))
        binding = record.get("input_bindings")
        if not binding:
            continue
        manifest_path = checked_reference(value, binding["before"])
        observation = state.load(manifest_path)
        item = {"check_id": observation["check_id"], "evidence_path": path, "bindings": binding,
                "inputs": observation["inputs"], "status": "verified"}
        try:
            require(event.get("artifact_hashes", {}).get(path) == sha(path), "Check evidence seal changed")
            validate_input_binding(value, repo, record)
        except (ValueError, OSError) as error:
            item.update(status="stale", error=str(error))
        result.append(item)
    return result


def confirm_completion_versions(value, summaries):
    """Check paths again after building the seal map for every repo."""
    guard = excluded_guard(value)
    for repo in summaries.values():
        deliveries = [item["version"] for item in repo.get("deliverables", []) if "store" in item["version"]]
        checks = [*repo.get("check_inputs", []),
                  *(row for rows in repo.get("slice_check_inputs", {}).values() for row in rows)]
        inputs = [row for check in checks for row in check["inputs"]]
        for row in deliveries + inputs:
            path, name = row["path"], row["store"]
            actual = store.observe(path, store_file(value, path, name), guard, hash_contents=False)
            expected = {key: row[key] for key in actual}
            expected["directories"] = [entry[:2] for entry in expected["directories"]]
            require(actual == expected, f"STORE path changed during completion: {path}")


def accepted_slices(contract_path, repo, ids):
    value = contract(contract_path)
    root = Path(value["repo_paths"][repo]).resolve()
    memo = {}
    items = {}
    if ids and has_bound_pre_review(value, repo) and repo in value.get("slice_schedules", {}):
        schedule, _ = checked_slice_schedule(value, repo, value["slice_schedules"][repo]["path"])
        items = {item["id"]: item for item in schedule["slices"]}

    def current(identifier, visiting):
        if identifier in memo:
            return memo[identifier]
        if identifier in visiting:
            return False
        directory = Path(contract_path).parent / repo / "slices" / identifier
        events = history(directory) if directory.is_dir() else []
        if not events or events[-1][2]["status"] != "accepted":
            return False
        event = events[-1][2]
        valid = all(state.file_state(state.safe_path(root, name)) == recorded
                    for name, recorded in event["accepted_files"].items())
        if valid and identifier in items:
            try:
                check_accepted_delivery(value, repo, items[identifier], event)
            except (ValueError, OSError):
                valid = False
        for dep, expected in event["dependency_states"].items():
            dep_events = history(Path(contract_path).parent / repo / "slices" / dep)
            valid = (valid and bool(dep_events) and sha(dep_events[-1][1]) == expected
                     and current(dep, visiting | {identifier}))
        memo[identifier] = valid
        return valid

    return {identifier for identifier in ids if current(identifier, set())}


def slice_gate(contract_path, repo, schedule_path, initial_path, source_path, out, amendment_path=None):
    record = prepare_slice_gate(contract_path, repo, schedule_path, initial_path, source_path, amendment_path)
    state.write_once(out, record)


def prepare_slice_gate(contract_path, repo, schedule_path, initial_path, source_path, amendment_path=None):
    """Certify that every slice is accepted, current and not stale before the repo-level lifecycle starts."""
    value = contract(contract_path)
    slicer.require_setup(state, Path(contract_path), value, read_policy(value))
    require_unreserved(value, contract_path, repo)
    schedule, plan = checked_slice_schedule(value, repo, schedule_path)
    initial = manifest(value, repo, initial_path)
    names = source_names(value, repo)
    root = Path(contract_path).parent / repo / "slices"
    latest, touched, authors, sealed = {}, set(), {}, [contract_path, schedule_path, initial_path, source_path]
    carried, carried_seals = carried_repo_scope(value, repo, schedule)
    sealed += carried_seals
    for applied in value.get("_amendments", []):
        sealed.append(applied["path"])
    for item in schedule["slices"]:
        events = history(root / item["id"]) if (root / item["id"]).is_dir() else []
        require(events and events[-1][2]["status"] == "accepted", f"Slice not accepted: {item['id']}")
        inherited_seals = {}
        immutable_paths = []
        for _, _, event in events:
            immutable_paths = check_event_seals(value, repo, event, inherited_seals)
            inherited_seals = event.get("artifact_hashes", {})
        contributions = {c["criterion_id"] for c in item["contributions"]}
        for applied in value.get("_amendments", []):
            if applied["criterion_id"] not in contributions:
                continue
            suffix = requirement_amendment_suffix(value, applied["criterion_id"])
            require(events[-1][2].get("amendment_sha256") in suffix,
                    "Amended slice requires current review and acceptance")
            accepted_review = state.load(absolute_file(events[-1][2].get("review_path")))
            require(accepted_review.get("amendment_sha256") in suffix,
                    "Amended slice requires current review and acceptance")
        latest[item["id"]] = events[-1]
        if has_bound_pre_review(value, repo):
            sealed += check_accepted_delivery(value, repo, item, events[-1][2])
        touched |= set(events[-1][2]["touched"])
        authors[item["id"]] = events[-1][2]["author_agent_id"]
        sealed += [str(events[-1][1]), *immutable_paths]
    # Repo certification binds ignored dependencies as well as writable source. Use
    # the repo lifecycle's already frozen dependency scope and exclusions, otherwise
    # this gate could never certify the same fingerprint as the next transition.
    # Slice-only historical callers without a repo lifecycle retain their old scope.
    repo_events = history(root.parent)
    dependency_scope, exclusions = [], []
    additions = []
    if repo_events:
        inherited_seals = {}
        for _, _, event in repo_events:
            check_event_seals(value, repo, event, inherited_seals)
            inherited_seals = event.get("artifact_hashes", {})
        repo_state = repo_events[-1][2]
        require(names.keys(carried) <= names.keys(repo_state.get("scope", [])),
                "Carried repository paths are missing from repo scope")
        dependency_scope = repo_state.get("source_scope", [])
        exclusions = repo_state.get("excludes", [])
        repo_initial = manifest(value, repo, repo_state["initial_manifest"])
        require(initial["fingerprint"] == repo_initial["fingerprint"],
                "Slice gate initial manifest differs from repo initial source")
        sealed.append(str(repo_events[-1][1]))
        if amendment_path:
            additions, amendment_seals = scope_amendment(contract_path, value, repo, amendment_path,
                                                          repo_events, initial)
            amendment = state.load(amendment_path)
            require(amendment["slice_states"] == {i: sha(p) for i, (_, p, _) in latest.items()},
                    "Scope amendment accepted slices changed")
            sealed += amendment_seals
        else:
            require(not repo_state.get("scope_amendment_path"), "Scope amendment required by repo history")
    else:
        require(not amendment_path and not carried, "Repo-owned paths require initialized repo history")
    final = fresh(value, repo, source_path, sorted(touched | set(dependency_scope) | set(additions) | set(carried)), exclusions)
    final_files = names.files(final["files"])
    if carried:
        source_contract = carried_seals[0]
        predecessor = with_read_policy(guarded_load(source_contract, value), read_policy(value))
        historical = manifest(predecessor, repo, carried_seals[-1])
        initial_files, historical_files = names.files(initial["files"]), names.files(historical["files"])
        for name in names.keys(carried):
            require(initial_files.get(name, state.MISSING) == historical_files.get(name, state.MISSING)
                    and final_files.get(name, state.MISSING) == historical_files.get(name, state.MISSING),
                    f"Carried repository path differs from predecessor: {name}")
    for identifier, (_, path, event) in latest.items():
        for name, recorded in event["accepted_files"].items():
            require(final_files.get(names.key(name), state.MISSING) == recorded,
                    f"Slice {identifier} is stale: {name} changed after acceptance; re-review it")
        for dep, dep_sha in event["dependency_states"].items():
            require(sha(latest[dep][1]) == dep_sha, f"Slice {identifier} is stale: predecessor {dep} was re-accepted")
    if (value.get("original_review_base", {}).get("repo") == repo
            and not any(item.get("repo") == repo and item.get("slice_id") is None
                        for item in value.get("budget_continuity", []))):
        require(repo_events, "Slice-only carryover requires initialized repo history")
        base_seals, owners, changed_paths = slice_only_review_base(
            value, repo, contract_path, repo_state.get("scope", []), repo_state.get("baseline_dir"), startup=initial)
        for path in changed_paths:
            require(path in names.keys(latest[owners[path]][2]["touched"]),
                    f"Slice-only predecessor path lacks fresh acceptance: {path}")
        sealed += base_seals
    unowned = names.changed(initial, final) - names.keys(touched | set(additions) | set(carried))
    require(not unowned, "Repo changes not owned by any accepted slice: " + ", ".join(sorted(unowned)))
    if amendment_path:
        before = manifest(value, repo, state.load(amendment_path)["before_manifest"])
        require(names.changed(before, final) <= names.keys(additions), "Scope amendment changed unapproved source")
    record = {"schema_version": VERSION, "run_id": value["run_id"], "repo": repo,
                           "source_fingerprint": final["fingerprint"], "slice_authors": authors,
                           "amendment_sha256": value.get("_amendment", {}).get("sha256"),
                           "slices": {i: sha(p) for i, (_, p, _) in latest.items()},
                           "touched_union": sorted(touched | set(carried)), "cross_slice_criteria": plan["cross_slice_criteria"],
                           "schedule_sha256": plan["schedule_sha256"], "artifact_hashes": seal_files(sealed)}
    if amendment_path:
        record["scope_amendment_path"] = str(amendment_path)
        record["amended_paths"] = sorted(additions)
    if carried:
        record["carried_repo_paths"] = sorted(carried)
    return record


def recovery_reference(run, reference, label, value):
    require(isinstance(reference, dict) and set(reference) == {"path", "sha256"},
            f"Slice repair recovery needs a path and hash for {label}")
    path = absolute_file(reference["path"], value)
    require(path.resolve().is_relative_to(run), f"Slice repair recovery {label} must be run-local")
    require(sha(path) == reference["sha256"], f"Slice repair recovery {label} hash mismatch")
    return str(path)


def gate_slice_histories(value, repo, gate, histories, *, verified=None):
    """Select the accepted history prefixes sealed by a gate, even after later slice operations."""
    require(set(gate.get("slices", {})) == set(histories), "Slice gate does not bind the approved schedule")
    prefixes = {}
    for identifier, events in histories.items():
        expected = gate["slices"][identifier]
        matches = [i for i, path, _ in events if gate["artifact_hashes"].get(str(path)) == expected]
        require(len(matches) == 1, f"Slice gate needs a sealed accepted state for {identifier}")
        prefix = events[:matches[0]]
        _, path, accepted = prefix[-1]
        require(sha(path) == expected and accepted.get("status") == "accepted",
                f"Slice gate does not bind an accepted state for {identifier}")
        inherited = {}
        for _, _, event in prefix:
            bound(value, repo, event)
            require(event.get("slice_id") == identifier and event.get("schedule_sha256") == gate["schedule_sha256"],
                    f"Foreign slice history for {identifier}")
            check_event_seals(value, repo, event, inherited, verified=verified)
            inherited = event["artifact_hashes"]
        prefixes[identifier] = prefix
    return prefixes


def slice_repair_recovery(contract_path, value, repo, events, recovery_path, source_path, final, historical_seals=None,
                          *, verified=None):
    """Account for accepted slice repairs without recreating a repo author phase."""
    run_path = Path(contract_path).parent
    run = run_path.resolve()
    live = historical_seals is None
    own_verification = verified is None
    if own_verification:
        verified = {}
    declaration = value.get("slice_schedules", {}).get(repo)
    require(declaration and events and events[-1][2]["status"] == "needs-fix",
            "Slice repair recovery requires a sliced repo in needs-fix")
    previous_path, previous = events[-1][1:]
    recovery_path = absolute_file(recovery_path, value)
    require(recovery_path.resolve().is_relative_to(run), "Slice repair recovery must be run-local")
    recovery = state.load(recovery_path)
    bound(value, repo, recovery)
    references = {key: recovery_reference(run, recovery.get(key), key, value)
                  for key in ("previous_state", "review", "slice_gate", "applied")}
    require(references["previous_state"] == str(previous_path) and references["review"] == previous["review_path"],
            "Slice repair recovery must bind the current needs-fix state and repo review")
    schedule_path = absolute_file(declaration["path"], value)
    schedule = state.load(schedule_path)
    items = {item["id"]: item for item in schedule["slices"]}
    gate = state.load(references["slice_gate"])
    bound(value, repo, gate)
    original_gate_path = absolute_file(previous.get("slice_gate_path"), value)
    original_gate = state.load(original_gate_path)
    bound(value, repo, original_gate)
    before = event_manifest(value, repo, previous)
    repo_review = state.load(references["review"])
    bound(value, repo, repo_review)
    require(repo_review.get("round") == previous.get("latest_review_round") and
            repo_review.get("source_fingerprint") == before["fingerprint"] and
            original_gate.get("source_fingerprint") == before["fingerprint"],
            "Slice repair recovery needs the original gate and review on the needs-fix source")
    for path in (original_gate_path, references["review"]):
        require(previous["artifact_hashes"].get(str(path)) == sha(path),
                "Original slice gate and repo review must be sealed by needs-fix")
    for proof_gate in (original_gate, gate):
        require(proof_gate.get("schedule_sha256") == declaration["sha256"] == sha(schedule_path),
                "Slice gate schedule changed")
        require(isinstance(proof_gate.get("artifact_hashes"), dict), "Slice gate is missing artifact seals")
        check_seals(proof_gate["artifact_hashes"], value, verified=verified)
    require(gate.get("source_fingerprint") == final["fingerprint"] and
            all(gate["artifact_hashes"].get(str(path)) == sha(path) for path in (source_path, previous_path)),
            "Slice gate is stale for needs-fix or the source capture. Run slice-gate again")
    require(Path(source_path).resolve().is_relative_to(run), "Recovery source manifest must be run-local")
    names = source_names(value, repo)
    require(before["head"] == final["head"], "Slice repair recovery cannot adopt a changed HEAD")
    changed = names.changed(before, final, missing=state.MISSING)
    require(changed, "Slice repair recovery needs a source change since the repo review")
    require(changed <= names.keys(previous["scope"]),
            "Slice repair recovery found changed frozen dependencies or source outside repo scope")
    if live:
        expected_gate = prepare_slice_gate(contract_path, repo, str(schedule_path),
                                           previous["initial_manifest"], source_path,
                                           previous.get("scope_amendment_path"))
        require(gate == expected_gate, "Slice gate differs from current acceptance proof. Run slice-gate again")
    histories = {identifier: history(run_path / repo / "slices" / state.relative_path(identifier), value)
                 for identifier in items}
    originals = gate_slice_histories(value, repo, original_gate, histories, verified=verified)
    current = gate_slice_histories(value, repo, gate, histories, verified=verified)
    if live:
        require(all(len(current[identifier]) == len(events) for identifier, events in histories.items()),
                "Slice gate is stale for current slice states. Run slice-gate again")
    plan = {"schedule_sha256": declaration["sha256"]}
    old_files, final_files = names.files(before["files"]), names.files(final["files"])
    reopened = {identifier for identifier in items if gate["slices"][identifier] != original_gate["slices"][identifier]}
    bindings = recovery.get("slices")
    require(isinstance(bindings, dict) and set(bindings) == reopened,
            "Slice repair recovery must bind every reaccepted slice")
    # A same-state repo grant may postdate the original repo review.
    review_event = next((event for _, _, event in reversed(events)
                         if event["status"] == "needs-fix" and not event.get("budget_grant_applied")), None)
    require(review_event and review_event["review_path"] == references["review"],
            "Slice repair recovery could not find the original repo review event")
    review_at = timestamp(review_event["at"])
    owned, edited_slices = set(), set()
    for identifier, prefix in current.items():
        _, old_path, old = originals[identifier][-1]
        _, accepted_path, accepted = prefix[-1]
        require(set(accepted["dependency_states"]) == set(items[identifier]["depends_on"]) and
                all(gate["slices"].get(dep) == digest for dep, digest in accepted["dependency_states"].items()),
                f"Slice {identifier} has stale dependency acceptance. Recheck and reaccept it")
        for event, files in ((old, old_files), (accepted, final_files)):
            accepted_files = event["accepted_files"]
            require(set(accepted_files) == set(event["touched"]) and
                    all(files.get(names.key(path), state.MISSING) == recorded
                        for path, recorded in accepted_files.items()),
                    f"Slice {identifier} source differs from its acceptance")
        if identifier not in reopened:
            continue
        binding = bindings[identifier]
        require(isinstance(binding, dict), f"Invalid recovery binding for slice {identifier}")
        checkpoint_path = recovery_reference(run, binding.get("checkpoint"), f"{identifier} checkpoint", value)
        require(recovery_reference(run, binding.get("previous_state"), f"{identifier} previous state", value) == str(old_path) and
                recovery_reference(run, binding.get("accepted_state"), f"{identifier} acceptance", value) == str(accepted_path),
                f"Stale slice recovery versions for {identifier}")
        suffix = prefix[len(originals[identifier]):]
        require(suffix, f"Slice {identifier} did not advance from the review gate")
        checkpoint = state.load(checkpoint_path)
        require(checkpoint.get("previous_state_path") == str(old_path),
                f"Slice {identifier} checkpoint is stale for the original acceptance")
        authorization_path = absolute_file(checkpoint.get("authorization_path"), value)
        authorization = state.load(authorization_path)
        require(timestamp(authorization.get("approved_at")) >= review_at,
                f"Slice {identifier} checkpoint authorization predates the repo review")
        target_delta = changed & names.keys(old["touched"])
        if target_delta:
            require(not owned & target_delta, "Slice repair recovery has overlapping changed file ownership")
            owned |= target_delta
            edited_slices.add(identifier)
        for sequence, _, event in suffix:
            prior_path, prior = prefix[sequence - 2][1:]
            require(all(event[field] == old[field] for field in ("touched", "author_agent_id", "base_manifest")),
                    f"Slice {identifier} changed scope, author or base during integration repair")
            require(event.get("integration_path") == checkpoint_path and
                    all(event["artifact_hashes"].get(str(path)) == sha(guard_path(path, value))
                        for path in (prior_path, checkpoint_path, event["source_manifest"])),
                    f"Slice {identifier} repair chain does not seal the supplied checkpoint and sources")
            boundary = timestamp(event["at"])
            require(timestamp(checkpoint.get("at")) <= boundary, "Integration checkpoint postdates its slice state")
            status, prior_status = event["status"], prior["status"]
            if event.get("deferral_applied"):
                audit_review_deferral(contract_path, value, repo, prefix, sequence - 1, identifier)
            require(status in SLICE_TRANSITIONS.get(prior_status, set())
                    or event.get("deferral_applied") is True
                    or recorded_binding_recheck(value, repo, event, prior, slice=True)
                    or (prior_status == "accepted" and status == "pre-review-passed"
                        and event.get("action") == "dependency-recheck")
                    or (prior_status == "capped" and status == "needs-fix" and event.get("is_continuation"))
                    or (prior_status == "capped" and status == "reviewed-with-findings"
                        and event.get("review_acceptance_path"))
                    or status == "capped" and prior_status == "needs-fix",
                    f"Slice {identifier} has an invalid transition before acceptance")
            siblings = {other: [entry for entry in history if timestamp(entry[2]["at"]) <= boundary]
                        for other, history in current.items() if other != identifier}
            snapshot = event_manifest(value, repo, event)
            integration_checkpoint(value, repo, contract_path, plan, items, identifier, prior,
                                   prefix[:sequence - 1], event, snapshot, sibling_histories=siblings,
                                   verified=verified)
        snapshot = event_manifest(value, repo, accepted)
        reviewed = prefix[-2][2]
        accepted_review = absolute_file(accepted.get("review_path"), value)
        require(accepted.get("review_path") == reviewed.get("review_path")
                and accepted["artifact_hashes"].get(str(accepted_review)) == sha(accepted_review)
                and review_source_matches(value, repo, reviewed, prefix[:-1], snapshot),
                f"Slice {identifier} acceptance requires a sealed review of the accepted source")
        snapshot_files = names.files(snapshot["files"])
        require(all(snapshot_files.get(names.key(path), state.MISSING) == recorded
                    for path, recorded in accepted["accepted_files"].items()),
                f"Slice {identifier} acceptance differs from its sealed source")
    require(changed == owned, "Slice repair recovery cannot attribute all source changes to authorized slices: "
            + ", ".join(sorted(changed - owned)))
    result, proofs = applied_findings(value, repo, references["applied"], references["review"], final, historical_seals)
    finding_slices = recovery.get("finding_slices")
    require(isinstance(finding_slices, dict) and set(finding_slices) == {item["id"] for item in result["applied"]},
            "Slice repair recovery must bind each applied finding to its changed slices")
    covered = set()
    for identifiers in finding_slices.values():
        require(isinstance(identifiers, list) and identifiers and all(isinstance(i, str) for i in identifiers)
                and set(identifiers) <= edited_slices
                and len(set(identifiers)) == len(identifiers), "Invalid applied finding slice scope")
        covered.update(identifiers)
    require(covered == edited_slices, "Slice repair recovery has changed slices without applied finding proof")
    if own_verification:
        check_seals(verified, value)
    return references, [str(recovery_path), *references.values(), *gate["artifact_hashes"], *proofs]


def batches(contract_path, repo):
    directory = Path(contract_path).parent / repo / "batches"
    found = {}
    for path in directory.glob("batch-*-*.json") if directory.is_dir() else []:
        match = re.fullmatch(r"batch-(\d+)-(start|barrier)\.json", path.name)
        require(match, f"Unexpected batch artifact: {path.name}")
        found.setdefault(int(match[1]), {})[match[2]] = path
    require(sorted(found) == list(range(1, len(found) + 1)), "Broken batch sequence")
    return directory, found


def batch_start(contract_path, repo, schedule_path, members, base_path, baseline_dir, scope, out):
    """Open one shared-checkout write window for a computed group; the orchestrator alone calls this."""
    value = contract(contract_path)
    slicer.require_setup(state, Path(contract_path), value, read_policy(value))
    require_unreserved(value, contract_path, repo)
    schedule, plan = checked_slice_schedule(value, repo, schedule_path)
    require(sorted(members) == sorted(next((g for g in plan["groups"] if set(members) <= set(g)), [])),
            "Members must be exactly one computed schedule group")
    by_id = {i["id"]: i for i in schedule["slices"]}
    root = Path(contract_path).parent / repo
    for identifier in members:
        require(not (root / "slices" / identifier).is_dir(), f"Slice already started: {identifier}")
        require(set(by_id[identifier]["depends_on"]) <= accepted_slices(contract_path, repo, set(by_id[identifier]["depends_on"])),
                f"Predecessors of {identifier} are not accepted")
    directory, found = batches(contract_path, repo)
    if found:
        last = found[max(found)]
        require("barrier" in last, "A batch is still open; close it at its barrier first")
        require(state.load(last["barrier"]).get("status") != "violation",
                "The previous batch ended in a violation; a human must resolve it")
    number = len(found) + 1
    require(Path(out).resolve() == (directory / f"batch-{number}-start.json").resolve(), "Invalid batch start path")
    baseline_dir = str(baseline_dir)
    require(Path(baseline_dir).is_absolute() and Path(baseline_dir).is_dir(), "Batch needs an absolute baseline directory")
    base = fresh(value, repo, base_path, scope)
    state.write_once(out, {"schema_version": VERSION, "run_id": value["run_id"], "repo": repo, "batch": number,
                           "members": sorted(members), "write_scopes": {i: by_id[i]["write_scope"] for i in members},
                           "base_manifest": str(base_path), "base_fingerprint": base["fingerprint"],
                           "baseline_dir": baseline_dir, "scope": list(scope), "schedule_sha256": plan["schedule_sha256"],
                           "at": datetime.now(timezone.utc).isoformat(), "status": "open",
                           "artifact_hashes": seal_files([contract_path, schedule_path, base_path])})


def batch_barrier(contract_path, repo, schedule_path, start_path, manifest_path, results_path, out):
    """Close a write window: all writers stopped, every change attributed to exactly one member, nothing else moved."""
    value = contract(contract_path)
    require_unreserved(value, contract_path, repo)
    _, plan = checked_slice_schedule(value, repo, schedule_path)
    start = state.load(absolute_file(start_path))
    bound(value, repo, start)
    check_seals(start["artifact_hashes"])
    directory, found = batches(contract_path, repo)
    number = start["batch"]
    require(found.get(number, {}).get("start") == Path(start_path) and "barrier" not in found[number]
            and number == max(found), "Barrier must close the latest open batch")
    require(Path(out).resolve() == (directory / f"batch-{number}-barrier.json").resolve(), "Invalid batch barrier path")
    require(start["schedule_sha256"] == plan["schedule_sha256"], "Schedule changed during batch")
    results = state.load(absolute_file(results_path))
    require(isinstance(results, list) and sorted(r.get("slice_id") for r in results) == start["members"],
            "A result is required for exactly every batch member")
    for result in results:
        state.text(result.get("agent_id"), "batch writer agent ID")
        require(result.get("status") in {"passed", "failed", "blocked", "interrupted"}, "Invalid writer status")
    base = manifest(value, repo, start["base_manifest"])
    final = fresh(value, repo, manifest_path, start["scope"])
    names = source_names(value, repo)
    spellings = names.spellings(base["files"].keys() | final["files"].keys())
    reported = {names.key(path): path for path in sorted(base["files"])}
    reported.update({names.key(path): path for path in sorted(final["files"])})
    changed = sorted(names.changed(base, final))
    owned, violations = {i: [] for i in start["members"]}, []
    if base.get("head") != final.get("head"):
        violations.append("git HEAD moved during the batch")
    for path in changed:
        owners = [i for i in start["members"]
                  if any(in_scope(name, start["write_scopes"][i], names) for name in spellings[path])]
        if len(owners) == 1:
            owned[owners[0]].append(reported[path])
        else:
            violations.append(f"{path}: " + ("no member owns it" if not owners else "several members own it"))
    if not violations and changed:
        try:
            delta = state.delta(value["repo_paths"][repo], start["baseline_dir"], [reported[p] for p in changed])
        except ValueError as error:
            violations.append(str(error))
        else:
            base_files = names.files(base["files"])
            for entry in delta["changes"]:
                if entry["before"] != base_files.get(names.key(entry["path"]), state.MISSING):
                    violations.append(f"{entry['path']}: baseline differs from the batch start state")
    record = {"schema_version": VERSION, "run_id": value["run_id"], "repo": repo, "batch": number,
              "members": start["members"], "base_manifest": start["base_manifest"], "final_manifest": str(manifest_path),
              "owned": owned, "results": {r["slice_id"]: r["status"] for r in results},
              "writers": {r["slice_id"]: r["agent_id"] for r in results}, "violations": violations,
              "status": "violation" if violations else ("closed" if all(r["status"] == "passed" for r in results)
                                                          else "closed-incomplete"),
              "at": datetime.now(timezone.utc).isoformat(),
              "artifact_hashes": seal_files([contract_path, start_path, manifest_path, results_path])}
    state.write_once(out, record)
    require(not violations, "Batch violation: " + "; ".join(violations))


SLICE_FIELDS = ("id", "title", "contributions", "write_scope", "depends_on", "interfaces", "targeted_checks",
                "resources", "parallel_allowed")


def scope_prefix(pattern):
    return scope.scope_prefix(pattern, state.relative_path)


def scopes_overlap(left, right):
    return scope.scopes_overlap(left, right, state.relative_path)


def predecessor_review_audit(value, repo, source, lineage_cache):
    if lineage_cache is None:
        return validate_history(source, repo, inherited_policy=read_policy(value))
    return GateFixLineage(value, repo, lineage_cache).audit(source, set())


def require_carried_repo_owners(schedule, changed, historical_scope, carried, names):
    missing, ambiguous = [], []
    repo_owned = names.keys(carried)
    for path in sorted(changed & names.keys(historical_scope)):
        owners = sum(in_scope(path, item["write_scope"], names) for item in schedule["slices"])
        owners += path in repo_owned
        if not owners:
            missing.append(path)
        elif owners > 1:
            ambiguous.append(path)
    require(not missing and not ambiguous, "; ".join(
        (["Historical approved paths lack a successor owner: " + ", ".join(missing)] if missing else [])
        + (["Historical approved paths have multiple successor owners: " + ", ".join(ambiguous)] if ambiguous else [])))


def carried_repo_scope(value, repo, schedule, *, lineage_cache=None):
    """Verify repo-owned paths carried from an approved predecessor amendment."""
    if (value.get("original_review_base", {}).get("repo") != repo
            and (value.get("_pending_replacement") or value.get("setup_replacement"))):
        item = next((entry for entry in value.get("budget_continuity", [])
                     if entry.get("repo") == repo and entry.get("slice_id") is None), None)
        if item and "recovery_sources" in item:
            raise ValueError("Replacement with multiple predecessor histories needs an established review base")
        if item:
            source = absolute_file(item.get("source_contract_path"), value)
            audit = predecessor_review_audit(value, repo, source, lineage_cache)
            require(audit["state_sha256"] == item.get("source_state_sha256")
                    and audit["history_sha256"] == item.get("source_history_sha256"),
                    "Predecessor history changed while checking carried scope")
            predecessor = with_read_policy(guarded_load(source, value), read_policy(value))
            latest = guarded_load(audit["state_path"], predecessor)
            initial = manifest(predecessor, repo, latest["initial_manifest"])
            historical = event_manifest(predecessor, repo, latest)
            names = source_names(predecessor, repo)
            changes = names.changed(initial, historical) & names.keys(latest.get("scope", []))
            require(not changes, "Replacement with predecessor changes requires original_review_base")
    declaration = schedule.get("carried_repo_scope")
    if declaration is None:
        if value.get("original_review_base", {}).get("repo") == repo:
            item = next((entry for entry in value.get("budget_continuity", [])
                         if entry.get("repo") == repo and entry.get("slice_id") is None), None)
            if item and "recovery_sources" not in item:
                source = absolute_file(item.get("source_contract_path"), value)
                predecessor = with_read_policy(guarded_load(source, value), read_policy(value))
                latest_path = absolute_file(item.get("source_state_path"), predecessor)
                require(guarded_sha(latest_path, predecessor) == item.get("source_state_sha256"),
                        "Carried repository scope predecessor state changed")
                latest = guarded_load(latest_path, predecessor)
                audit = predecessor_review_audit(value, repo, source, lineage_cache)
                require(audit["state_sha256"] == item.get("source_state_sha256")
                        and audit["history_sha256"] == item.get("source_history_sha256"),
                        "Carried repository scope predecessor history changed")
                names = source_names(value, repo)
                initial = manifest(predecessor, repo, latest["initial_manifest"])
                historical = event_manifest(predecessor, repo, latest)
                require_carried_repo_owners(schedule, names.changed(initial, historical),
                                            latest.get("scope", []), [], names)
        return [], []
    require(isinstance(declaration, dict) and declaration.get("owner") == "repo",
            "Carried repository scope needs a repo owner")
    require(value.get("original_review_base", {}).get("repo") == repo,
            "Carried repository scope needs the predecessor review base")
    paths = declaration.get("paths")
    require(isinstance(paths, list) and paths and all(isinstance(path, str) for path in paths),
            "Carried repository scope needs paths")
    names = source_names(value, repo)
    require(len(names.keys(paths)) == len(paths), "Carried repository scope paths must be unique")
    for path in paths:
        state.relative_path(path)
        require(not any(char in path for char in "*?[]"), "Carried repository scope needs exact paths")
        guard_path(Path(value["repo_paths"][repo]) / path, value, scope=True)
        require(not any(in_scope(path, item["write_scope"], names) for item in schedule["slices"]),
                "Carried repository path belongs to a slice")
    continuity = [item for item in value.get("budget_continuity", [])
                  if item.get("repo") == repo and item.get("slice_id") is None]
    require(len(continuity) == 1 and "recovery_sources" not in continuity[0],
            "Carried repository scope needs one predecessor")
    item = continuity[0]
    source = absolute_file(item.get("source_contract_path"), value)
    audit = predecessor_review_audit(value, repo, source, lineage_cache)
    require(audit["state_sha256"] == item.get("source_state_sha256")
            and audit["history_sha256"] == item.get("source_history_sha256"),
            "Carried repository scope predecessor history changed")
    predecessor = with_read_policy(guarded_load(source, value), read_policy(value))
    latest = guarded_load(audit["state_path"], predecessor)
    amendment_path = absolute_file(declaration.get("source_amendment_path"), predecessor)
    require(str(amendment_path) == latest.get("scope_amendment_path")
            and guarded_sha(amendment_path, predecessor) == declaration.get("source_amendment_sha256"),
            "Carried repository scope amendment binding differs")
    amendment = guarded_load(amendment_path, predecessor)
    require(names.keys(paths) <= names.keys(amendment.get("paths", [])),
            "Carried repository scope includes paths without predecessor approval")
    initial = manifest(predecessor, repo, latest["initial_manifest"])
    historical = event_manifest(predecessor, repo, latest)
    changes = names.changed(initial, historical)
    require(names.keys(paths) <= changes,
            "Carried repository scope includes paths without predecessor changes")
    required = {names.key(path) for path in amendment.get("paths", [])
                if names.key(path) in changes and not any(
                    in_scope(path, entry["write_scope"], names) for entry in schedule["slices"])}
    require(names.keys(paths) == required, "Carried repository scope must cover all unassigned approved paths")
    require_carried_repo_owners(schedule, changes, latest.get("scope", []), paths, names)
    return paths, [str(source), audit["state_path"], str(amendment_path), latest["source_manifest"]]


def slice_schedule(contract_path, repo, schedule_path):
    """Validate a human-approved slice schedule and return execution groups.

    Groups are computed from depends_on, never trusted from the proposal. A group may hold several slices
    only when every member allows parallelism, scopes and resources are disjoint and the approved
    max_parallel allows it; otherwise members run sequentially in separate groups.
    """
    _, plan = checked_slice_schedule(contract(contract_path), repo, schedule_path)
    return plan


def selected_slice(value, repo, slice_id=None, schedule_path=None):
    if slice_id is None:
        require(schedule_path is None, "--schedule needs --slice")
        return None
    require(schedule_path, "--slice needs --schedule")
    schedule, _ = checked_slice_schedule(value, repo, schedule_path)
    item = next((entry for entry in schedule["slices"] if entry["id"] == slice_id), None)
    require(item is not None, "Unknown slice")
    return item


def checked_slice_schedule(value, repo, schedule_path, *, lineage_cache=None):
    """Validate the sealed schedule in the caller's contract and read policy."""
    require(repo in value["repos"], "Unknown slice repo")
    path = absolute_file(schedule_path, value)
    content = guarded_bytes(path, value)
    schedule_hash = hashlib.sha256(content).hexdigest()
    schedule = json.loads(content)
    require(isinstance(schedule, dict) and schedule.get("schema_version") == VERSION
            and schedule.get("run_id") == value["run_id"] and schedule.get("repo") == repo,
            "Slice schedule is not bound to this run/repo")
    state.text(schedule.get("approved_by"), "slice schedule approver")
    require(schedule.get("approved") is True, "Slice schedule is not explicitly approved")
    timestamp(schedule.get("approved_at"))
    declared = value.get("slice_schedules", {}).get(repo)
    require(isinstance(declared, dict) and declared.get("path") == str(path) and declared.get("sha256") == schedule_hash,
            "Approved slice schedule must be declared in the contract with its hash")
    concurrency = schedule.get("max_parallel", 1)
    require(type(concurrency) is int and 1 <= concurrency <= 3, "max_parallel must be an integer from 1 to 3")
    items = schedule.get("slices")
    ids = unique_ids(items, "slices")
    require(ids, "Slice schedule cannot be empty")
    added_ids = {criterion["id"] for addition in value.get("_fix_amendments", [])
                 for criterion in addition["criteria"]}
    criteria = {c["id"] for c in value["criteria"] if repo in c["repos"] and c["id"] not in added_ids}
    mandatory = {c["id"] for c in value["criteria"] if repo in c["repos"] and c["mandatory"]
                 and c["id"] not in added_ids}
    contributors = {}
    root = Path(value["repo_paths"][repo])
    exclusions = repo_read_excludes(value, repo)
    for item in items:
        state.relative_path(item["id"])
        for field in SLICE_FIELDS:
            require(field in item, f"Slice {item['id']} lacks {field}")
        state.text(item["title"], "slice title")
        require(type(item["parallel_allowed"]) is bool, "parallel_allowed must be boolean")
        for field in ("write_scope", "resources"):
            require(isinstance(item[field], list) and all(isinstance(x, str) and x for x in item[field]),
                    f"Slice {item['id']} {field} must be a list of strings")
        require(item["write_scope"], f"Slice {item['id']} needs a write_scope")
        for scope in item["write_scope"]:
            prefix = scope_prefix(scope)
            require(prefix or not exclusions, "Slice write scope intersects read_excludes")
            if prefix:
                guard_path(root.joinpath(*prefix), value, scope=True)
        require(isinstance(item["contributions"], list) and item["contributions"], "Slice needs contributions")
        for contribution in item["contributions"]:
            require(contribution.get("criterion_id") in criteria, "Contribution references unknown criterion")
            state.text(contribution.get("part"), "contribution part")
            contributors.setdefault(contribution["criterion_id"], set()).add(item["id"])
        require(isinstance(item["depends_on"], list) and set(item["depends_on"]) <= ids
                and item["id"] not in item["depends_on"], f"Slice {item['id']} has invalid depends_on")
        for check in item["targeted_checks"]:
            require(isinstance(check, dict), "targeted_checks entries must be objects")
            require(("command" in check) != ("argv" in check), "Slice check needs exactly one of command or argv")
            state.text(check.get("verification"), "slice check verification")
    carried_repo_scope(value, repo, schedule, lineage_cache=lineage_cache)
    if (value.get("original_review_base", {}).get("repo") == repo
            and not any(item.get("repo") == repo and item.get("slice_id") is None
                        for item in value.get("budget_continuity", []))):
        run_root = next((parent for parent in path.parents if parent.name == value["run_id"]), None)
        require(value.get("_contract_path") or run_root is not None,
                "Slice-only schedule requires its run directory")
        contract_path = value.get("_contract_path") or str(run_root / "contract.json")
        _, owners, changed = slice_only_review_base(value, repo, contract_path, None,
                                                     value["original_review_base"]["first_touch_baseline"])
        by_id = {item["id"]: item for item in items}
        names = source_names(value, repo)
        for changed_path in changed:
            matches = [identifier for identifier, item in by_id.items()
                       if in_scope(changed_path, item["write_scope"], names)]
            require(matches == [owners[changed_path]],
                    f"Slice-only predecessor path lacks its approved owner: {changed_path}")
    require(mandatory <= set(contributors), "Mandatory criteria without any slice contribution: "
            + ", ".join(sorted(mandatory - set(contributors))))
    for deliverable in value.get("deliverables", {}).get(repo, []):
        scope = delivery_scope(deliverable)
        if scope and scope["scope"] == "slice":
            identifier = scope["slice_id"]
            require(identifier in ids and any(identifier in contributors.get(criterion, [])
                                               for criterion in deliverable["criterion_ids"]),
                    "Deliverable slice must exist and contribute to a linked criterion")
    for item in items:
        _, pending = deliverable_selection(value, repo, item)
        pending_paths = {entry["path"] for entry in value.get("deliverables", {}).get(repo, [])
                         if entry["id"] in pending and delivery_scope(entry)}
        require(not any(pending_paths.intersection(check.get("input_paths", []))
                        for check in value["pre_review_checks"][repo]),
                "Shared pre-review check uses a pending deliverable; use a required gate")
    cross = {cid for cid, owners in contributors.items() if len(owners) > 1}
    require(set(schedule.get("cross_slice_criteria", [])) == cross,
            "cross_slice_criteria must list exactly the criteria that several slices contribute to: "
            + ", ".join(sorted(cross)))
    # Topological levels (Kahn); a cycle leaves slices unplaced.
    remaining = {item["id"]: set(item["depends_on"]) for item in items}
    by_id = {item["id"]: item for item in items}
    levels, done = [], set()
    while remaining:
        ready = sorted(i for i, deps in remaining.items() if deps <= done)
        require(ready, "Slice dependencies contain a cycle")
        levels.append(ready)
        done |= set(ready)
        for i in ready:
            del remaining[i]
    groups = []
    for level in levels:
        pending = list(level)
        while pending:
            batch = [pending.pop(0)]
            for candidate in list(pending):
                if len(batch) >= concurrency:
                    break
                members = [by_id[i] for i in batch] + [by_id[candidate]]
                if all(m["parallel_allowed"] for m in members) and not any(
                        scopes_overlap(x, y) for a in members for b in members if a is not b
                        for x in a["write_scope"] for y in b["write_scope"]) and not any(
                        set(a["resources"]) & set(b["resources"]) for a in members for b in members if a is not b):
                    batch.append(candidate)
                    pending.remove(candidate)
            groups.append(batch)
    return schedule, {"groups": groups, "cross_slice_criteria": sorted(cross), "schedule_sha256": schedule_hash}


def gate_budget_certificate(contract_path, value, repo, events, *, lineage_cache=None):
    certificate_path = guard_path(contract_path.parent / "completion.json", value)
    if not certificate_path.is_file():
        return None
    record = guarded_load(certificate_path, value)
    require(isinstance(record, dict), "Invalid completion certificate")
    require(record.get("schema_version") == VERSION and record.get("run_id") == value["run_id"]
            and record.get("workflow") == value["workflow"] and record.get("status") == "completed",
            "Invalid completion certificate identity")
    replacements = all_setup_replacements(value, contract_path, lineage_cache=lineage_cache)
    if replacements or "setup_replacements" in record:
        require(record.get("setup_replacements") == replacements, "Completion replacement chain mismatch")
        for replacement in replacements:
            require(record.get("artifact_hashes", {}).get(replacement["closure_path"]) == replacement["closure_sha256"]
                    and record.get("artifact_hashes", {}).get(replacement["contract_path"]) == replacement["contract_sha256"],
                    "Completion replacement seal mismatch")
            require(all(record.get("artifact_hashes", {}).get(path) == digest
                        for path, digest in replacement["files"].items()), "Completion setup artifact seal mismatch")
    repos = record.get("repos")
    require(isinstance(repos, dict) and set(value["repos"]) <= repos.keys(),
            "Completion certificate is missing a contract repository")
    candidate = repos[repo]
    require(isinstance(candidate, dict), "Invalid completion certificate repository")
    certified_state = candidate.get("state_path")
    require(isinstance(certified_state, str), "Completion certificate is missing its verified state")
    anchor = next(((path, event) for _, path, event in events if str(path) == certified_state), None)
    seals = record.get("artifact_hashes")
    require(isinstance(seals, dict) and anchor is not None and anchor[1]["status"] == "verified"
            and seals.get(certified_state) == guarded_sha(anchor[0], value)
            and seals.get(str(contract_path)) == guarded_sha(contract_path, value),
            "Completion certificate state/contract seal mismatch")
    state_dir = anchor[0].parent
    sealed_states = []
    for path in map(Path, seals):
        match = re.fullmatch(r"state-(\d+)\.json", path.name)
        if match and path.parent == state_dir:
            sealed_states.append((int(match[1]), str(path)))
    require(max(sealed_states)[1] == certified_state,
            "Completion certificate does not name its latest sealed repository state")
    has_budget = ("gate_fix_budget" in candidate or "gate_fix_history_sha256" in candidate
                  or "gate_fix_budget" in anchor[1])
    return candidate if has_budget else None


def validate_history(contract_path, repo, visited_contracts=None, read_excludes=(), *,
                     inherited_policy=(), lineage_cache=None, lineage_out=None, verified_out=None, _candidate=None):
    """Audit immutable lifecycle state and grant chains without recapturing today's source."""
    if lineage_cache is None:
        lineage_cache = {}
    contract_file = absolute_file(contract_path, {"_read_policy": inherited_policy})
    visited = set(visited_contracts or ())
    identity = guarded_resolve(contract_file, {"_read_policy": inherited_policy})
    require(identity not in visited,
            "Historical budget reference cycle/current-run ancestry detected")
    visited.add(identity)
    value = guarded_load(contract_file, {"_read_policy": inherited_policy})
    require(isinstance(value, dict) and value.get("schema_version") == VERSION
            and value.get("workflow") in {"ship", "fix"}, "Invalid historical workflow contract")
    require(contract_file.parent.name == value.get("run_id"), "Contract/run directory mismatch")
    require(repo in value.get("repos", []), "Unknown historical repo")
    if read_excludes:
        inherited_policy = (*inherited_policy, (value["repo_paths"][repo], read_excludes))
    value = with_read_policy(value, inherited_policy)
    guard_path(contract_file, value)
    fix_registrations = fix_amendment_records(contract_file, value)
    registration_states = {item["state_path"] for item in fix_registrations}
    require("slicer_draft" not in value, "Slicer draft is not a lifecycle contract")
    if value["workflow"] == "ship":
        slicer.validate_binding(state, contract_file, value, read_policy(value), historical=True)
    if value.get("setup_replacement") is not None:
        replacement_chain(value, contract_file)
        pending = reserve_predecessors(value, contract_file, guarded_sha(contract_file, value), value,
                                       lineage_cache=lineage_cache)
        require(not pending, "Predecessor reservation is missing")
    continuity, _ = continuity_declarations(value, historical=True)
    events = history(contract_file.parent / state.relative_path(repo), value)
    require(events, "No lifecycle history")
    require(events[0][2].get("status") == "initialized", "Historical lifecycle must start initialized")
    if _candidate is not None:
        sequence, event_path, record = _candidate
        require(sequence == len(events) + 1 and event_path == contract_file.parent / repo / f"state-{sequence}.json"
                and not event_path.exists() and record.get("budget_grant_applied") is True,
                "Invalid prospective grant state")
        events.append(_candidate)
    transition_audit = repo_history.TransitionAuditAccess(
        absolute_file=absolute_file,
        accept_review_findings=accept_review_findings,
        audit_review_deferral=audit_review_deferral,
        manifest=manifest,
        prior_lifecycle_event=prior_lifecycle_event,
        recorded_binding_recheck=recorded_binding_recheck,
        require=require,
        sha=sha)
    expected_gate_fixes = repo_history.audit_transition_counters(
        contract_file, value, repo, events, registration_states, access=transition_audit, state=state,
        transitions=TRANSITIONS, terminal=TERMINAL, review_limit=REVIEW_FIX_BUDGET)
    recovery_audit = repo_history.RecoveryAuditAccess(
        applied_findings=applied_findings,
        bound=bound,
        check_event_seals=check_event_seals,
        event_manifest=event_manifest,
        require=require,
        slice_repair_recovery=slice_repair_recovery,
        validate_repo_finding_freshness=validate_repo_finding_freshness,
        validate_repo_partial_retry=validate_repo_partial_retry)
    verified_seals = repo_history.audit_recovery_seals(contract_file, value, repo, events, access=recovery_audit)
    certificate = gate_budget_certificate(contract_file, value, repo, events, lineage_cache=lineage_cache)
    lineage = GateFixLineage(value, repo, lineage_cache)
    limit, grants = review_budget(events, contract_file, value, repo, visited,
                                  gate_lineage=lineage, certificate=certificate)
    latest = events[-1][2]
    for item in continuity:
        if item.get("repo") == repo and item.get("slice_id") is not None:
            budget_continuity(value, repo, contract_file, item["slice_id"], visited_contracts=visited)
    if latest.get("scope_amendment_path"):
        scope_amendment(contract_path, value, repo, latest["scope_amendment_path"], events,
                        manifest(value, repo, latest["initial_manifest"]))
    check_seals(verified_seals, value)
    if _candidate is not None:
        return
    if verified_out is not None:
        verified_out.update(verified_seals)
    result = {"run_id": value["run_id"], "repo": repo, "latest_status": latest["status"],
            "review_fix_count": latest.get("review_fix_count", 0), "review_fix_limit": limit,
            "state_path": str(events[-1][1]), "state_sha256": sha(events[-1][1]),
            "granted_additional_passes": sum(item["additional_passes"] for item in grants),
            "grants": grants,
            "gate_fix_budget": lineage.summary(expected_gate_fixes),
            "history_sha256": lineage.history_hash(sha(contract_file),
                                                   [(path.name, sha(path)) for _, path, _ in events]),
            "states": len(events), "status": "valid"}
    if historical_budget_used(grants):
        result["historical_used_passes"] = historical_budget_used(grants)
    if lineage_out is not None:
        lineage_out.update(lineage.runs)
    return result


def pending_slice_recovery(events):
    if events and events[-1][2]["status"] in {"edited-unverified", "pre-review-passed"}:
        for _, _, event in reversed(events):
            if event["status"] in {"implemented", "edited-unverified"}:
                return event if event.get("slice_repair_recovery_path") else None
    return None


def recovery_reservation_access():
    return recovery_reservation.RecoveryReservationAccess(
        guarded_load=guarded_load,
        guarded_names=guarded_names,
        guarded_resolve=guarded_resolve,
        guarded_sha=guarded_sha,
        require=require,
        run_local_evidence_path=run_local_evidence_path,
        guarded_exists=guarded_exists)


def pending_repo_recovery(contract_path, value, repo, events, *, ignore_invalid=False):
    return recovery_reservation.pending_repo_recovery(contract_path, value, repo, events,
                                                       ignore_invalid=ignore_invalid,
                                                       access=recovery_reservation_access())


def repo_recovery_reservation_status(contract_path, value, reservation):
    return recovery_reservation.repo_recovery_reservation_status(contract_path, value, reservation,
                                                                  access=recovery_reservation_access())


def review_budget_status(contract_path, repo, slice_id=None):
    """Read-only pre-dispatch budget check bound to the repo's latest immutable state."""
    contract_file = absolute_file(contract_path)
    value = contract(contract_file)
    require(repo in value["repos"], "Unknown review-budget repo")
    check_related_budgets(value, repo, contract_file)
    directory = contract_file.parent / repo
    if slice_id is not None:
        schedules = value.get("slice_schedules", {})
        require(repo in schedules, "Repository has no slice schedule")
        plan = slice_schedule(contract_file, repo, schedules[repo]["path"])
        require(any(slice_id in group for group in plan["groups"]), "Unknown slice")
        directory = directory / "slices" / slice_id
    events = history(directory)
    require(events, "No lifecycle history")
    inherited = {}
    for _, path, event in events:
        bound(value, repo, event)
        if slice_id is not None:
            require(event.get("slice_id") == slice_id and event.get("schedule_sha256") == plan["schedule_sha256"],
                    "Slice history belongs to a different slice or schedule")
        check_event_seals(value, repo, event, inherited)
        inherited = event.get("artifact_hashes", {})
    lineage = GateFixLineage(value, repo) if slice_id is None else None
    limit, grants = (review_budget(events, contract_file, value, repo, gate_lineage=lineage) if slice_id is None
                     else (events[-1][2].get("review_fix_limit", SLICE_REVIEW_FIX_BUDGET), []))
    latest_path, latest = events[-1][1:]
    scope = (sorted(set(latest.get("scope", [])) | set(latest.get("source_scope", [])))
             if slice_id is None else latest.get("touched", []))
    current = state.capture(value["repo_paths"][repo], scope, latest.get("excludes", []),
                            repo_read_excludes(value, repo), policies=read_policy(value))
    recorded = manifest(value, repo, latest["source_manifest"])
    changed = sorted(source_names(value, repo).changed(recorded, current, missing=state.MISSING))
    source_matches = not changed and recorded["head"] == current["head"]
    context = latest
    if latest.get("status") == "capped" and len(events) >= 2:
        context = prior_lifecycle_event(events)[2]
    elif (latest.get("status") == "blocked" and len(events) >= 2
          and events[-2][2].get("status") == "needs-fix"
          and latest.get("review_path") == events[-2][2].get("review_path")):
        context = events[-2][2]
    findings = []
    review_path = context.get("review_path")
    recovery = pending_slice_recovery(events) if slice_id is None else None
    if review_path and (context.get("status") == "needs-fix" or recovery):
        findings = state.load(absolute_file(review_path))["findings"]
    active_ids = set(context.get("deferred_finding_ids", []))
    actionable = [item for item in findings if item["id"] not in active_ids]
    used = latest.get("review_fix_count", 0)
    historical_used = historical_budget_used(grants)
    result = {"run_id": value["run_id"], "repo": repo, "state_path": str(latest_path),
            "state_sha256": sha(latest_path), "latest_status": latest["status"],
            "limit": limit, "used_passes": used, "remaining_passes": max(0, limit - used),
            "exhausted": used >= limit, "open_finding_ids": sorted(item["id"] for item in findings),
            "open_findings": findings,
            "repair_finding_ids": sorted(item["id"] for item in actionable),
            "deferred_finding_ids": sorted(active_ids),
            "findings_by_severity": {severity: sum(item.get("severity") == severity for item in findings)
                                     for severity in ("Critical", "Warning", "Suggestion")},
            "source_matches_state": source_matches, "changed_source_paths": changed,
            "grants": grants, "status": "valid"}
    if slice_id is None:
        reservation = pending_repo_recovery(contract_file, value, repo, events)
        if reservation:
            result.update(repo_recovery_reservation_status(contract_file, value, reservation))
            result["remaining_passes"] = max(0, result["remaining_passes"] - 1)
            result["exhausted"] = result["remaining_passes"] == 0
    if slice_id is not None:
        result["slice_id"] = slice_id
    elif latest["status"] == "needs-fix" and not source_matches and repo in value.get("slice_schedules", {}):
        result["next_step"] = (
            "HEAD changed since the repo review. Reconcile HEAD before recovery."
            if recorded["head"] != current["head"] else
            "For authorized and reaccepted slice repairs, run slice-gate and submit slice_repair_recovery_path "
            "via transition. Follow the repo review fix recovery procedure in PROTOCOL.md."
            + (" A user-approved budget grant bound to the recovery is required." if used >= limit else ""))
    if lineage is not None:
        result["gate_fix_budget"] = lineage.summary(latest.get("gate_fix_count", 0))
    continuity = budget_continuity(value, repo, contract_file, slice_id)
    if continuity:
        result.update({"historical_used_passes": continuity["used_passes"],
                       "historical_effective_limit": continuity["effective_limit"],
                       "cumulative_used_passes": continuity["used_passes"] + used,
                       "continuity": continuity})
    if historical_used:
        result.update({"historical_used_passes": historical_used,
                       "cumulative_used_passes": historical_used + used})
    return result


def repo_partial_recovery(contract_path, value, repo, events, phase_id, retry_id, capsule_path=None, *, historical=False):
    """Build the recovery declaration exclusively from recorded observations."""
    root = Path(contract_path).parent
    require(len(events) >= 2 and events[-2][2].get("status") == "needs-fix"
            and events[-1][2].get("status") == "blocked", "Recovery needs adjacent needs-fix and blocked states")
    require(value.get("telemetry_policy", {}).get("repair_phase_required") and not value.get("from_review"),
            "Recovery requires repo repair telemetry")
    for identifier in (phase_id, retry_id):
        require(isinstance(identifier, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", identifier)
                and identifier not in {".", ".."}, "Invalid recovery phase ID")
    require(phase_id != retry_id, "Retry phase ID must be unique")
    prior_path, prior = events[-2][1:]
    blocked_path, blocked = events[-1][1:]
    for key in ("scope", "scope_path", "source_scope", "source_scope_path", "excludes", "baseline_dir",
                "initial_manifest", "review_path", "review_fingerprint", "latest_review_round",
                "current_author_agent_id", "original_agent_id", "review_fix_count", "review_fix_limit"):
        require(prior.get(key) == blocked.get(key), f"Blocked state changed {key}")
    if not historical:
        for path_key, scope_key in (("scope_path", "scope"), ("source_scope_path", "source_scope")):
            require(scope_input(blocked.get(path_key, blocked["scope_path"]), value)
                    == sorted(blocked.get(scope_key, blocked["scope"])), f"Stale {path_key}")
    telemetry = root / "telemetry"
    start_path, end_path = [absolute_file(telemetry / f"{phase_id}-{suffix}.json", value)
                            for suffix in ("start", "end")]
    start, end = [guarded_load(path, value) for path in (start_path, end_path)]
    expected = {"schema_version": VERSION, "run_id": value["run_id"], "workflow": value["workflow"],
                "repo": repo, "phase_id": phase_id, "phase": "review-fix", "action": "review-fix",
                "previous_state_sha256": guarded_sha(prior_path, value),
                "round": prior["latest_review_round"], "slice_id": None}
    for boundary in (start, end):
        require(guarded_resolve(boundary.get("previous_state_path"), value) == guarded_resolve(prior_path, value),
                "Interrupted repair phase previous state path mismatch")
        for key, expected_value in expected.items():
            require(boundary.get(key) == expected_value, f"Interrupted repair phase {key} mismatch")
    require(start.get("event") == "phase-start"
            and end.get("event") == "phase-end" and end.get("start_sha256") == guarded_sha(start_path, value)
            and start.get("session_id") == end.get("session_id")
            and end.get("status") in {"blocked", "failed", "interrupted"}
            and end.get("end_reason") in END_REASONS - {"done"}, "Invalid interrupted repair phase")
    old_author = prior.get("current_author_agent_id") or prior.get("original_agent_id")
    author = end.get("agent_id")
    state.text(author, "actual interrupted repair author")
    require(start.get("agent_id") == old_author, "Interrupted repair author mismatch")
    paths = [str(contract_path), str(prior_path), str(blocked_path), str(start_path), str(end_path),
             prior["source_manifest"], blocked["source_manifest"], prior["review_path"]]
    if start.get("capsule_path"):
        require(value.get("author_rotation") == "capsule" and author != old_author
                and start.get("capsule_path") == end.get("capsule_path"), "Invalid interrupted handoff")
        capsule_paths = check_repair_capsule(contract_path, value, repo, start["capsule_path"], events[:-1],
                                             old_author, prior["source_fingerprint"], require_local_manifest=True)
        require(all(start.get(field) == end.get(field) == guarded_sha(path, value)
                    for field, path in zip(("capsule_sha256", "capsule_manifest_sha256"), capsule_paths)),
                "Interrupted capsule seal mismatch")
        paths += capsule_paths
    else:
        require(author == old_author, "Interrupted author changed without capsule")
    before, partial = event_manifest(value, repo, prior), event_manifest(value, repo, blocked)
    captures = [record.get("repair_source") for record in (start, end)]
    for capture, expected_manifest in zip(captures, (before, partial)):
        require(isinstance(capture, dict) and capture.get("contract_sha256") == guarded_sha(contract_path, value)
                and capture.get("manifest") == expected_manifest, "Interrupted repair source observation mismatch")
    require(timestamp(prior["at"]) <= timestamp(start["at"]) <= timestamp(captures[0]["observed_at"])
            <= timestamp(end["at"]) <= timestamp(captures[1]["observed_at"]) <= timestamp(blocked["at"]),
            "Interrupted repair observation times do not match states")
    require(before["head"] == partial["head"], "Partial repair changed Git HEAD")
    names = source_names(value, repo)
    changed = names.changed(before, partial)
    require(changed and changed <= names.keys(prior["scope"]), "Partial repair changed unowned source")
    patterns = value.get("write_scope", {}).get(repo, prior["scope"])
    if before["head"] is None:
        require(all(not any(c in path for c in "*?[]") and not path.endswith("/") for path in patterns)
                and names.keys(patterns) <= names.keys(prior["scope"])
                and names.keys(patterns) <= names.keys(before["files"])
                and names.keys(patterns) <= names.keys(partial["files"]),
                "Non-Git partial repair lacks exact write-scope observations")
    require(all(in_scope(path, patterns, names) for path in changed), "Partial repair changed source outside write scope")
    initial = manifest(value, repo, prior["initial_manifest"])
    initial_files = names.files(initial["files"])
    initial_changed = names.changed(initial, partial) & names.keys(prior["scope"])
    for path in initial_changed:
        baseline = state.baseline_record(Path(value["repo_paths"][repo]), Path(prior["baseline_dir"]), path,
                                         guard=lambda item: guard_path(item, value))
        require(baseline is not None and baseline.get("state") == initial_files.get(names.key(path), state.MISSING)
                and state.file_state(state.safe_path(Path(prior["baseline_dir"]), baseline["path"],
                                                     guard=lambda item: guard_path(item, value))) == baseline["state"],
                "Partial repair first-touch baseline differs from run start")
    checkpoint_path = run_local_evidence_path(end.get("checkpoint_path"), root, value, "Partial checkpoint")
    require(guarded_sha(checkpoint_path, value) == end.get("checkpoint_sha256"), "Partial checkpoint seal mismatch")
    checkpoint = guarded_load(checkpoint_path, value)
    bound(value, repo, checkpoint)
    findings = guarded_load(prior["review_path"], value)
    bound(value, repo, findings)
    older_reviews = [guarded_load(event["review_path"], value) for _, _, event in events[:-2]
                     if event.get("status") in {"needs-fix", "reviewed"}
                     and event.get("review_path") and event["review_path"] != prior["review_path"]
                     and not event.get("budget_grant_applied") and not event.get("deferral_applied")]
    state.findings(findings, repo, prior["latest_review_round"], before, older_reviews)
    require(prior.get("review_fingerprint") == before["fingerprint"], "Partial repair review is stale")
    state.applied(checkpoint, findings)
    require(not checkpoint["applied"], "Partial checkpoint reports completed findings")
    deferred = set(prior.get("deferred_finding_ids", []))
    finding_ids = {item["id"] for item in findings["findings"]} - deferred
    require(finding_ids and {item["id"] for item in checkpoint["failed"]} == finding_ids
            and {item["id"] for item in checkpoint["skipped"]} == deferred,
            "Partial checkpoint finding set mismatch")
    paths.append(str(checkpoint_path))
    retry_start_path = telemetry / f"{retry_id}-start.json"
    retry_start = (guarded_load(retry_start_path, value) if guarded_exists(retry_start_path, value) else None)
    retry_boundary = timestamp(retry_start["at"]) if retry_start else datetime.now(timezone.utc)
    for name in guarded_names(telemetry, value):
        if not name.endswith("-start.json") or name in {start_path.name, retry_start_path.name}:
            continue
        other_path = telemetry / name
        other = guarded_load(other_path, value)
        if (other.get("phase") not in {"implement", "review-fix", "gate-fix"}
                or other.get("repo") not in {None, repo}):
            continue
        other_end_path = telemetry / name.replace("-start.json", "-end.json")
        other_start = timestamp(other.get("at"))
        if other_start >= retry_boundary:
            continue
        if guarded_exists(other_end_path, value):
            other_end = guarded_load(other_end_path, value)
            finish = timestamp(other_end.get("repair_source", {}).get("observed_at", other_end.get("at")))
            require(finish <= timestamp(prior["at"]),
                    "Another writer overlaps the partial repair")
        else:
            raise ValueError("Open writer overlaps the partial repair")
    if value.get("author_rotation", "resume") == "capsule":
        require(capsule_path, "Actual partial author capsule is required")
        paths += check_repair_capsule(contract_path, value, repo, capsule_path, events, author,
                                      partial["fingerprint"], require_local_manifest=True)
    else:
        require(not capsule_path, "Resume policy does not use a handoff capsule")
    return {"schema_version": VERSION, "kind": "ship-repo-partial-repair-recovery-v1",
            "run_id": value["run_id"], "repo": repo, "phase_id": phase_id, "retry_phase_id": retry_id,
            "author_agent_id": author, "capsule_path": capsule_path, "before_fingerprint": before["fingerprint"],
            "partial_fingerprint": partial["fingerprint"], "finding_ids": sorted(finding_ids),
            "changed_paths": sorted(changed),
            "artifact_hashes": seal_files([str(guarded_resolve(p, value)) for p in paths], value)}


def recovery_dependency_access():
    return recovery_dependencies.RecoveryDependencyAccess(
        bound=bound,
        event_manifest=event_manifest,
        fix_amendment_records=fix_amendment_records,
        fresh=fresh,
        guarded_exists=guarded_exists,
        guarded_load=guarded_load,
        guarded_names=guarded_names,
        guarded_resolve=guarded_resolve,
        guarded_sha=guarded_sha,
        history=history,
        read_policy=read_policy,
        repo_read_excludes=repo_read_excludes,
        require=require,
        run_local_evidence_path=run_local_evidence_path,
        spec=spec,
        state=state,
        timestamp=timestamp,
        validate_history=validate_history)


def validate_retry_predecessor_dependencies(contract_path, value, repo, predecessor, snapshots, *, through=None):
    return recovery_dependencies.validate_retry_predecessor_dependencies(
        contract_path, value, repo, predecessor, snapshots, through=through, access=recovery_dependency_access())


def validate_retry_dependencies(contract_path, value, repo, previous, finding_ids, snapshots, at, *, historical):
    return recovery_dependencies.validate_retry_dependencies(
        contract_path, value, repo, previous, finding_ids, snapshots, at, historical=historical,
        access=recovery_dependency_access())


def inspect_failed_repo_retry(contract_path, value, repo, events, start_path, *, visited=None):
    """Validate a failed reserved retry and return its actual author and sealed inputs."""
    root = Path(contract_path).parent
    start_path = absolute_file(start_path, value)
    start = guarded_load(start_path, value)
    phase_id = start.get("phase_id")
    require(isinstance(phase_id, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", phase_id)
            and phase_id not in {".", ".."}
            and start_path == root / "telemetry" / f"{phase_id}-start.json",
            "Invalid reserved retry start path")
    visited = set(visited or ())
    require(phase_id not in visited, "Reserved retry chain contains a cycle")
    visited.add(phase_id)
    recovery_path = run_local_evidence_path(start.get("repair_recovery_path"), root, value,
                                            "Repo partial repair recovery")
    require(guarded_sha(recovery_path, value) == start.get("repair_recovery_sha256"),
            "Reserved partial recovery changed")
    recovery = guarded_load(recovery_path, value)
    bound(value, repo, recovery)
    if recovery.get("kind") == "ship-repo-partial-repair-recovery-v1":
        rebuilt = repo_partial_recovery(contract_path, value, repo, events, recovery.get("phase_id"),
                                        phase_id, recovery.get("capsule_path"), historical=True)
    else:
        require(recovery.get("kind") == "ship-repo-partial-retry-continuation-v1",
                "Unsupported reserved recovery declaration")
        previous_id = recovery.get("failed_phase_id")
        require(isinstance(previous_id, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", previous_id)
                and previous_id not in {".", ".."}, "Invalid predecessor retry phase ID")
        predecessor_path = root / "telemetry" / f"{previous_id}-start.json"
        predecessor = inspect_failed_repo_retry(contract_path, value, repo, events, predecessor_path,
                                                visited=visited)
        rebuilt = repo_retry_continuation_declaration(contract_path, value, repo, events, predecessor,
                                                       phase_id, recovery.get("capsule_path"))
        predecessor_end = guarded_load(root / "telemetry" / f"{previous_id}-end.json", value)
        require(timestamp(predecessor_end["repair_source"]["observed_at"]) <= timestamp(start["at"]),
                "Retry continuation overlaps its predecessor")
        for name in guarded_names(root / "telemetry", value):
            if not name.endswith("-start.json"):
                continue
            other_path = root / "telemetry" / name
            if str(other_path) in predecessor["artifact_hashes"] or other_path == start_path:
                continue
            other = guarded_load(other_path, value)
            if (other.get("phase") in {"implement", "review-fix", "gate-fix"}
                    and other.get("repo") in {None, repo}
                    and timestamp(predecessor_end["repair_source"]["observed_at"]) <= timestamp(other.get("at"))
                    <= timestamp(start["at"])):
                raise ValueError("Another writer overlaps the retry continuation")
    require(recovery == rebuilt, "Reserved recovery declaration does not match its observations")
    end_path = absolute_file(root / "telemetry" / f"{phase_id}-end.json", value)
    end = guarded_load(end_path, value)
    previous_path, previous = events[-1][1:]
    expected = {"schema_version": VERSION, "run_id": value["run_id"], "workflow": value["workflow"],
                "repo": repo, "phase_id": phase_id, "phase": "review-fix", "action": "review-fix",
                "previous_state_sha256": guarded_sha(previous_path, value),
                "round": previous["latest_review_round"], "slice_id": None,
                "capsule_path": recovery.get("capsule_path")}
    require(all(guarded_resolve(boundary.get("previous_state_path"), value)
                == guarded_resolve(previous_path, value) for boundary in (start, end))
            and all(all(boundary.get(k) == v for k, v in expected.items()) for boundary in (start, end))
            and start.get("event") == "phase-start" and end.get("event") == "phase-end"
            and start.get("agent_id") == recovery["author_agent_id"]
            and end.get("start_sha256") == guarded_sha(start_path, value)
            and start.get("session_id") == end.get("session_id")
            and end.get("status") in {"blocked", "failed", "interrupted"}
            and end.get("end_reason") in END_REASONS - {"done"},
            "Invalid failed reserved retry boundaries")
    author = end.get("agent_id")
    state.text(author, "actual retry author")
    require((author != recovery["author_agent_id"]) if recovery.get("capsule_path")
            else (author == recovery["author_agent_id"]), "Failed retry author mismatch")
    partial = event_manifest(value, repo, previous)
    captures = [boundary.get("repair_source") for boundary in (start, end)]
    for capture in captures:
        require(isinstance(capture, dict) and capture.get("contract_sha256") == guarded_sha(contract_path, value)
                and capture.get("manifest") == partial, "Failed retry source observation mismatch")
    require(timestamp(previous["at"]) <= timestamp(start["at"]) <= timestamp(captures[0]["observed_at"])
            <= timestamp(end["at"]) <= timestamp(captures[1]["observed_at"]) <= datetime.now(timezone.utc),
            "Failed retry observation times invalid")
    for name in guarded_names(root / "telemetry", value):
        if not name.endswith("-start.json"):
            continue
        other_path = root / "telemetry" / name
        if other_path == start_path or str(guarded_resolve(other_path, value)) in recovery["artifact_hashes"]:
            continue
        other = guarded_load(other_path, value)
        if (other.get("phase") not in {"implement", "review-fix", "gate-fix"}
                or other.get("repo") not in {None, repo}
                or timestamp(other.get("at")) > timestamp(captures[1]["observed_at"])):
            continue
        other_end_path = other_path.with_name(name.replace("-start.json", "-end.json"))
        require(guarded_exists(other_end_path, value), "Open writer overlaps the failed retry")
        other_end = guarded_load(other_end_path, value)
        require(timestamp(other_end.get("repair_source", {}).get("observed_at", other_end.get("at")))
                <= timestamp(start["at"]), "Another writer overlaps the failed retry")
    checkpoint_path = run_local_evidence_path(end.get("checkpoint_path"), root, value, "Retry checkpoint")
    require(guarded_sha(checkpoint_path, value) == end.get("checkpoint_sha256"),
            "Failed retry checkpoint seal mismatch")
    checkpoint = guarded_load(checkpoint_path, value)
    bound(value, repo, checkpoint)
    findings = guarded_load(previous["review_path"], value)
    state.applied(checkpoint, findings)
    require(not checkpoint["applied"]
            and {item["id"] for item in checkpoint["failed"]} == set(recovery["finding_ids"])
            and {item["id"] for item in checkpoint["skipped"]} == set(previous.get("deferred_finding_ids", [])),
            "Failed retry checkpoint does not retain all unfinished findings")
    paths = [str(start_path), str(end_path), str(recovery_path), str(checkpoint_path),
             *recovery["artifact_hashes"]]
    if recovery.get("kind") == "ship-repo-partial-retry-continuation-v1":
        snapshots = start.get("repo_recovery_dependencies")
        require(snapshots is not None and snapshots == end.get("repo_recovery_dependencies"),
                "Failed retry dependency observations differ")
        require_no_retry_dependency_writers(contract_path, value, repo, snapshots, start["at"],
                                             end["repair_source"]["observed_at"])
        predecessor = guarded_load(root / "telemetry" / f"{recovery['failed_phase_id']}-start.json", value)
        validate_retry_predecessor_dependencies(contract_path, value, repo, predecessor, snapshots, through=start["at"])
        paths += validate_retry_dependencies(contract_path, value, repo, previous, recovery["finding_ids"],
                                             snapshots, start["at"], historical=True)
    if recovery.get("capsule_path"):
        capsule = guarded_load(recovery["capsule_path"], value)
        for field, path in (("capsule_sha256", recovery["capsule_path"]),
                            ("capsule_manifest_sha256", capsule["manifest_path"])):
            require(start.get(field) == end.get(field) == guarded_sha(path, value),
                    "Failed retry capsule seal mismatch")
    return {"phase_id": phase_id, "author_agent_id": author, "finding_ids": recovery["finding_ids"],
            "source_fingerprint": partial["fingerprint"],
            "artifact_hashes": seal_files([str(guarded_resolve(path, value)) for path in paths], value)}


def repo_retry_continuation_declaration(contract_path, value, repo, events, inspected, retry_id, capsule_path):
    paths = list(inspected["artifact_hashes"])
    if value.get("author_rotation", "resume") == "capsule":
        require(capsule_path, "Actual retry author capsule is required")
        require(str(guarded_resolve(capsule_path, value)) not in inspected["artifact_hashes"],
                "Retry capsule was already used")
        paths += check_repair_capsule(contract_path, value, repo, capsule_path, events,
                                      inspected["author_agent_id"], inspected["source_fingerprint"],
                                      require_local_manifest=True)
    else:
        require(not capsule_path, "Resume policy does not use a handoff capsule")
    return {"schema_version": VERSION, "kind": "ship-repo-partial-retry-continuation-v1",
            "run_id": value["run_id"], "repo": repo, "phase_id": inspected["phase_id"],
            "failed_phase_id": inspected["phase_id"], "retry_phase_id": retry_id,
            "author_agent_id": inspected["author_agent_id"], "capsule_path": capsule_path,
            "source_fingerprint": inspected["source_fingerprint"], "finding_ids": inspected["finding_ids"],
            "artifact_hashes": seal_files(paths, value)}


def prepare_repo_retry_continuation(contract_path, value, repo, events, failed_phase_id, retry_id, capsule_path=None):
    """Prepare a declaration for the next attempt against the unchanged blocked source."""
    for identifier in (failed_phase_id, retry_id):
        require(isinstance(identifier, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", identifier)
                and identifier not in {".", ".."}, "Invalid recovery phase ID")
    require(failed_phase_id != retry_id, "Retry phase ID must be unique")
    telemetry = Path(contract_path).parent / "telemetry"
    pending = pending_repo_recovery(contract_path, value, repo, events)
    require(pending and pending[1].get("phase_id") == failed_phase_id,
            "Failed retry does not hold the current reservation")
    inspected = inspect_failed_repo_retry(contract_path, value, repo, events, pending[0])
    budget = review_budget_status(contract_path, repo)
    require(budget["used_passes"] < budget["limit"], "Reserved review-fix pass exceeds budget")
    require(budget["source_matches_state"], "Current source differs from blocked state")
    latest = events[-1][2]
    stale = [item.get("check_id") for item in check_input_status(value, repo, latest)
             if item.get("status") == "stale"]
    require(not stale, "Stale check inputs: " + ", ".join(stale))
    scope = sorted(set(latest.get("scope", [])) | set(latest.get("source_scope", [])))
    current = state.capture(value["repo_paths"][repo], scope, latest.get("excludes", []),
                            repo_read_excludes(value, repo), policies=read_policy(value))
    require(current == event_manifest(value, repo, latest), "Current source capture differs from blocked state")
    dependencies = repo_retry_dependency_snapshots(contract_path, value, repo, inspected["finding_ids"])
    validate_retry_predecessor_dependencies(contract_path, value, repo, pending[1], dependencies,
                                            through=datetime.now(timezone.utc).isoformat())
    end = guarded_load(telemetry / f"{failed_phase_id}-end.json", value)
    end_at = timestamp(end["repair_source"]["observed_at"])
    for name in guarded_names(telemetry, value):
        if not name.endswith(("-start.json", "-end.json")):
            continue
        path = telemetry / name
        boundary = guarded_load(path, value)
        require(boundary.get("phase_id") != retry_id, "Retry phase ID already used")
        if (name.endswith("-start.json") and boundary.get("phase") in {"implement", "review-fix", "gate-fix"}
                and boundary.get("repo") in {None, repo} and timestamp(boundary.get("at")) >= end_at):
            raise ValueError("Another writer started after the failed retry")
        if capsule_path and boundary.get("capsule_path"):
            require(guarded_resolve(boundary["capsule_path"], value) != guarded_resolve(capsule_path, value),
                    "Retry capsule was already used")
    return repo_retry_continuation_declaration(contract_path, value, repo, events, inspected, retry_id, capsule_path)


def repo_retry_dependency_snapshots(contract_path, value, repo, finding_ids, *, require_current=True):
    return recovery_dependencies.repo_retry_dependency_snapshots(
        contract_path, value, repo, finding_ids, require_current=require_current, access=recovery_dependency_access())


def require_no_retry_dependency_writers(contract_path, value, repo, snapshots, start_at, end_at):
    return recovery_dependencies.require_no_retry_dependency_writers(
        contract_path, value, repo, snapshots, start_at, end_at, access=recovery_dependency_access())


def repo_retry_evidence_context(contract_path, value, repo, retry_id, finding_id):
    """Capture the active retry and every repository needed by one finding."""
    root = Path(contract_path).parent
    require(repo in value["repos"], "Unknown recovery evidence repo")
    events = history(root / repo, value)
    require(events, "Recovery evidence requires repository history")
    pending = pending_repo_recovery(contract_path, value, repo, events)
    require(pending and pending[1].get("phase_id") == retry_id, "Recovery evidence phase is not reserved")
    telemetry = root / "telemetry"
    require(not guarded_exists(telemetry / f"{retry_id}-end.json", value),
            "Recovery evidence requires an open retry phase")
    declaration_path = run_local_evidence_path(pending[1].get("repair_recovery_path"), root, value,
                                               "Repo partial retry continuation")
    declaration = guarded_load(declaration_path, value)
    require(declaration.get("kind") == "ship-repo-partial-retry-continuation-v1",
            "Recovery evidence requires a retry continuation")
    require(finding_id in declaration.get("finding_ids", []), "Finding is not part of the reserved retry")
    findings = guarded_load(events[-1][2]["review_path"], value)["findings"]
    finding = next((item for item in findings if item.get("id") == finding_id), None)
    require(finding is not None, "Recovery finding is missing")
    snapshots = repo_retry_dependency_snapshots(contract_path, value, repo, [finding_id])
    start_dependencies = pending[1].get("repo_recovery_dependencies")
    require(isinstance(start_dependencies, dict)
            and all(start_dependencies.get(name) == snapshot for name, snapshot in snapshots.items()),
            "Recovery dependencies changed since retry start")
    require(snapshots[repo]["source"]["fingerprint"] == declaration["source_fingerprint"],
            "Recovery evidence source differs from the reserved retry")
    return {"retry_phase_id": retry_id, "retry_start_sha256": guarded_sha(pending[0], value),
            "finding_id": finding_id, "verification_kind": finding["verification_kind"],
            "contract_sha256": guarded_sha(contract_path, value), "repositories": snapshots}


def repo_retry_observation_paths(value, repo, evidence, finding_id, retry_start_path, *, historical=False):
    """Validate evidence against a source-bound observation inside a retry."""
    root = Path(retry_start_path).parent.parent
    observation_id = evidence.get("recovery_observation_phase_id")
    require(isinstance(observation_id, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", observation_id)
            and observation_id not in {".", ".."}, "Finding evidence lacks a recovery observation phase")
    paths = [absolute_file(root / "telemetry" / f"{observation_id}-{suffix}.json", value)
             for suffix in ("start", "end")]
    start, end = [guarded_load(path, value) for path in paths]
    retry_start = guarded_load(retry_start_path, value)
    retry_id = retry_start["phase_id"]
    expected_phase = "checker" if evidence.get("kind") == "static" else "requirement-check"
    context = start.get("recovery_evidence_context")
    require(isinstance(context, dict) and context == end.get("recovery_evidence_context")
            and start.get("event") == "phase-start" and end.get("event") == "phase-end"
            and start.get("phase") == end.get("phase") == expected_phase
            and start.get("repo") == end.get("repo") == repo
            and start.get("run_id") == end.get("run_id") == value["run_id"]
            and start.get("workflow") == end.get("workflow") == value["workflow"]
            and start.get("phase_id") == end.get("phase_id") == observation_id
            and start.get("session_id") == end.get("session_id")
            and start.get("finding_id") == end.get("finding_id") == finding_id
            and start.get("recovery_phase_id") == end.get("recovery_phase_id") == retry_id
            and context.get("retry_phase_id") == retry_id and context.get("finding_id") == finding_id
            and context.get("verification_kind") == evidence.get("kind")
            and context.get("retry_start_sha256") == guarded_sha(retry_start_path, value)
            and context.get("contract_sha256") == guarded_sha(root / "contract.json", value)
            and end.get("start_sha256") == guarded_sha(paths[0], value)
            and end.get("status") == "passed", "Invalid recovery evidence phase")
    require(timestamp(retry_start["at"]) <= timestamp(start["at"])
            <= timestamp(start.get("recovery_evidence_observed_at"))
            <= timestamp(end["at"]) <= timestamp(end.get("recovery_evidence_observed_at")),
            "Recovery observation predates the retry")
    retry_end_path = root / "telemetry" / f"{retry_id}-end.json"
    retry_end = guarded_load(retry_end_path, value) if guarded_exists(retry_end_path, value) else None
    if retry_end is not None:
        require(timestamp(end["recovery_evidence_observed_at"]) <= timestamp(retry_end["at"]),
                "Recovery observation ended after retry")
    checkpoint = run_local_evidence_path(end.get("checkpoint_path"), root, value, "Recovery observation")
    require(guarded_sha(checkpoint, value) == end.get("checkpoint_sha256"),
            "Recovery observation checkpoint changed")
    observation = guarded_load(checkpoint, value)
    bound(value, repo, observation)
    require(observation.get("recovery_observation_phase_id") == observation_id,
            "Recovery observation checkpoint names a different phase")
    for field in ("claims", "kind", "producer", "status", "environment", "data_scope",
                  "before_manifest", "after_manifest", "artifact_paths"):
        require(observation.get(field) == evidence.get(field), "Recovery observation differs: " + field)
    fields = ("assertion",) if expected_phase == "checker" else ("command", "exit_code")
    for field in fields:
        require(observation.get(field) == evidence.get(field), "Recovery observation differs: " + field)
    if expected_phase == "checker":
        checker = end.get("agent_id")
        state.text(checker, "recovery checker agent ID")
        require(evidence.get("producer") == "checker" and checker != retry_start.get("agent_id")
                and (retry_end is None or checker != retry_end.get("agent_id")),
                "Recovery checker must be independent of the repair author")
        sites = observation.get("sites")
        require(isinstance(sites, list) and sites and all(isinstance(item, str) and item.strip() for item in sites),
                "Recovery checker inspection needs observed sites")
        for name in value["repos"]:
            for _, _, event in history(root / name, value):
                if timestamp(event["at"]) <= timestamp(start["at"]):
                    require(checker not in {event.get("original_agent_id"), event.get("current_author_agent_id"),
                                            event.get("author_agent_id")},
                            "Recovery checker must be independent of implementation authors")
    else:
        require(evidence.get("producer") == "orchestrator" and evidence.get("exit_code") == 0,
                "Recovery command did not pass independently")
    snapshots = context.get("repositories")
    require(isinstance(snapshots, dict) and repo in snapshots, "Recovery observation lacks source states")
    require_no_retry_dependency_writers(root / "contract.json", value, repo, snapshots,
                                        start["at"], end["recovery_evidence_observed_at"])
    retry_dependencies = retry_start.get("repo_recovery_dependencies")
    require(isinstance(retry_dependencies, dict)
            and all(retry_dependencies.get(name) == snapshot for name, snapshot in snapshots.items()),
            "Recovery observation dependency differs from retry start")
    previous_path = run_local_evidence_path(retry_start.get("previous_state_path"), root, value,
                                            "Recovery predecessor state")
    require(guarded_sha(previous_path, value) == retry_start.get("previous_state_sha256"),
            "Recovery predecessor state changed")
    previous = guarded_load(previous_path, value)
    inherited_paths = {str(guarded_resolve(path, value)) for path in previous.get("artifact_hashes", {})}
    declaration = guarded_load(retry_start["repair_recovery_path"], value)
    inherited_paths.update(str(guarded_resolve(path, value)) for path in declaration.get("artifact_hashes", {}))
    if expected_phase == "checker":
        for path in declaration.get("artifact_hashes", {}):
            artifact = Path(path)
            if (guarded_resolve(artifact.parent, value) != guarded_resolve(root / "telemetry", value)
                    or not artifact.name.endswith(("-start.json", "-end.json"))):
                continue
            boundary = guarded_load(artifact, value)
            if boundary.get("phase") in {"implement", "review-fix", "gate-fix"}:
                require(checker != boundary.get("agent_id"),
                        "Recovery checker must be independent of earlier repair authors")
    prior_phase_ids = {Path(path).name.removesuffix("-start.json")
                       for path in declaration.get("artifact_hashes", {})
                       if guarded_resolve(Path(path).parent, value) == guarded_resolve(root / "telemetry", value)
                       and path.endswith("-start.json")}
    for name in guarded_names(root / "telemetry", value):
        if not name.endswith("-end.json"):
            continue
        earlier = guarded_load(root / "telemetry" / name, value)
        if (earlier.get("repo") != repo or earlier.get("recovery_phase_id") not in prior_phase_ids
                or timestamp(earlier.get("at")) >= timestamp(start["at"]) or not earlier.get("checkpoint_path")):
            continue
        earlier_checkpoint = run_local_evidence_path(earlier["checkpoint_path"], root, value,
                                                      "Earlier recovery observation")
        earlier_start = absolute_file(root / "telemetry" / name.replace("-end.json", "-start.json"), value)
        require(earlier.get("start_sha256") == guarded_sha(earlier_start, value),
                "Earlier recovery observation phase changed")
        require(guarded_sha(earlier_checkpoint, value) == earlier.get("checkpoint_sha256"),
                "Earlier recovery observation changed")
        prior_observation = guarded_load(earlier_checkpoint, value)
        paths.extend([str(root / "telemetry" / name), str(earlier_start), str(earlier_checkpoint)])
        for artifact in prior_observation.get("artifact_paths", []):
            inherited_paths.add(str(guarded_resolve(absolute_file(artifact, value), value)))
            paths.append(artifact)
    require(not {str(guarded_resolve(absolute_file(path, value), value)) for path in evidence["artifact_paths"]}
            & inherited_paths, "Recovery finding evidence reuses an earlier artifact")
    findings = guarded_load(previous["review_path"], value)["findings"]
    finding = next((item for item in findings if item.get("id") == finding_id), None)
    require(finding is not None and finding.get("verification_kind") == evidence.get("kind"),
            "Recovery observation does not match the finding")
    criteria = list(value.get("criteria", []))
    for registration in fix_amendment_records(root / "contract.json", value):
        if timestamp(registration["at"]) <= timestamp(start["at"]):
            criteria.extend(registration["criteria"])
    expected_repos = {repo}
    for identifier in finding.get("criterion_ids", []):
        criterion = next((item for item in criteria if item.get("id") == identifier and repo in item["repos"]), None)
        require(criterion is not None, "Recovery finding criterion is missing")
        expected_repos.update(criterion["repos"])
    require(set(snapshots) == expected_repos, "Recovery dependency observations are incomplete")
    for name, snapshot in snapshots.items():
        require(name in value["repos"] and isinstance(snapshot, dict), "Unknown recovery dependency")
        state_path = run_local_evidence_path(snapshot.get("state_path"), root, value, "Recovery dependency state")
        events = history(root / name, value)
        require(any(guarded_resolve(path, value) == guarded_resolve(state_path, value) for _, path, _ in events)
                and guarded_sha(state_path, value) == snapshot.get("state_sha256"),
                "Recovery dependency state changed")
        observed = guarded_load(state_path, value)
        source = event_manifest(value, name, observed)
        require(source == snapshot.get("source"), "Recovery dependency observation changed")
        if not historical:
            require(guarded_resolve(events[-1][1], value) == guarded_resolve(state_path, value),
                    "Recovery dependency state is stale")
            scope = sorted(set(observed.get("scope", [])) | set(observed.get("source_scope", [])))
            fresh(value, name, observed["source_manifest"], scope, observed.get("excludes", []))
        paths.append(str(state_path))
    for field in ("before_manifest", "after_manifest"):
        require(manifest(value, repo, evidence[field]) == snapshots[repo]["source"],
                "Recovery evidence source differs from the observed source")
    paths.append(str(checkpoint))
    return [str(guarded_resolve(path, value)) for path in paths]


def validate_repo_finding_freshness(value, applied, start_path, settled_at, *, historical=False):
    start = guarded_load(start_path, value)
    digest = guarded_sha(start_path, value)
    recovery = guarded_load(start["repair_recovery_path"], value)
    continuation = recovery.get("kind") == "ship-repo-partial-retry-continuation-v1"
    paths = []
    for entry in applied["applied"]:
        for path in entry.get("evidence_paths", []):
            evidence = guarded_load(absolute_file(path, value), value)
            require(evidence.get("repo_repair_start_sha256") == digest
                    and timestamp(start["at"]) <= timestamp(evidence.get("repo_repair_recorded_at"))
                    <= timestamp(settled_at), "Finding evidence is not bound to the retry")
            if continuation:
                paths += repo_retry_observation_paths(value, start["repo"], evidence, entry["id"], start_path,
                                                      historical=historical)
    return paths


def validate_repo_partial_retry(contract_path, value, repo, events, recovery_path, retry_id, final, applied_path, *,
                                historical=False, settled_at=None):
    root = Path(contract_path).parent
    path = run_local_evidence_path(recovery_path, root, value, "Repo partial repair recovery")
    recovery = guarded_load(path, value)
    bound(value, repo, recovery)
    if recovery.get("kind") == "ship-repo-partial-retry-continuation-v1":
        failed_id = recovery.get("failed_phase_id")
        require(isinstance(failed_id, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", failed_id)
                and failed_id not in {".", ".."}, "Invalid predecessor retry phase ID")
        prior_start = root / "telemetry" / f"{failed_id}-start.json"
        inspected = inspect_failed_repo_retry(contract_path, value, repo, events, prior_start)
        rebuilt = repo_retry_continuation_declaration(contract_path, value, repo, events, inspected,
                                                       retry_id, recovery.get("capsule_path"))
        require(final == event_manifest(value, repo, events[-1][2]),
                "Retry continuation source differs from blocked state")
    else:
        rebuilt = repo_partial_recovery(contract_path, value, repo, events, recovery.get("phase_id"),
                                        retry_id, recovery.get("capsule_path"), historical=historical)
    require(recovery == rebuilt, "Repo partial repair recovery changed or has invalid bindings")
    telemetry = root / "telemetry"
    start_path, end_path = [absolute_file(telemetry / f"{retry_id}-{suffix}.json", value)
                            for suffix in ("start", "end")]
    start, end = [guarded_load(p, value) for p in (start_path, end_path)]
    previous_path, previous = events[-1][1:]
    expected = {"schema_version": VERSION, "run_id": value["run_id"], "workflow": value["workflow"],
                "repo": repo, "phase_id": retry_id, "phase": "review-fix", "action": "review-fix",
                "previous_state_sha256": guarded_sha(previous_path, value),
                "round": previous["latest_review_round"], "slice_id": None,
                "capsule_path": recovery.get("capsule_path")}
    require(all(guarded_resolve(record.get("previous_state_path"), value) == guarded_resolve(previous_path, value)
                for record in (start, end)), "Retry previous state path mismatch")
    require(all(all(record.get(k) == v for k, v in expected.items()) for record in (start, end))
            and start.get("event") == "phase-start" and end.get("event") == "phase-end"
            and start.get("agent_id") == recovery["author_agent_id"] and end.get("status") == "passed"
            and end.get("start_sha256") == guarded_sha(start_path, value)
            and start.get("session_id") == end.get("session_id")
            and end.get("repair_recovery_path") in {None, start.get("repair_recovery_path")}
            and guarded_resolve(start.get("repair_recovery_path"), value) == guarded_resolve(path, value)
            and start.get("repair_recovery_sha256") == guarded_sha(path, value), "Invalid retry phase binding")
    checkpoint = run_local_evidence_path(end.get("checkpoint_path"), root, value, "Retry applied checkpoint")
    applied_file = run_local_evidence_path(applied_path, root, value, "Retry applied result")
    require(guarded_resolve(checkpoint, value) == guarded_resolve(applied_file, value)
            and guarded_sha(checkpoint, value) == end.get("checkpoint_sha256"),
            "Retry checkpoint does not bind the applied result")
    author = end.get("agent_id")
    state.text(author, "retry author")
    require((author != recovery["author_agent_id"]) if recovery.get("capsule_path")
            else (author == recovery["author_agent_id"]), "Retry author mismatch")
    captures = [boundary.get("repair_source") for boundary in (start, end)]
    partial = event_manifest(value, repo, previous)
    for capture, expected_manifest in zip(captures, (partial, final)):
        require(isinstance(capture, dict) and capture.get("contract_sha256") == guarded_sha(contract_path, value)
                and capture.get("manifest") == expected_manifest, "Retry source observation mismatch")
    require(timestamp(previous["at"]) <= timestamp(start["at"]) <= timestamp(captures[0]["observed_at"])
            <= timestamp(end["at"]) <= timestamp(captures[1]["observed_at"]) <= datetime.now(timezone.utc),
            "Retry observation times invalid")
    if recovery.get("kind") == "ship-repo-partial-retry-continuation-v1":
        prior_end = guarded_load(telemetry / f"{recovery['failed_phase_id']}-end.json", value)
        require(timestamp(prior_end["repair_source"]["observed_at"]) <= timestamp(start["at"]),
                "Retry continuation overlaps its predecessor")
        snapshots = start.get("repo_recovery_dependencies")
        require(snapshots is not None and snapshots == end.get("repo_recovery_dependencies"),
                "Retry dependency observations differ")
        require_no_retry_dependency_writers(contract_path, value, repo, snapshots, start["at"],
                                             end["repair_source"]["observed_at"])
        predecessor = guarded_load(telemetry / f"{recovery['failed_phase_id']}-start.json", value)
        validate_retry_predecessor_dependencies(contract_path, value, repo, predecessor, snapshots, through=start["at"])
        dependency_paths = validate_retry_dependencies(contract_path, value, repo, previous,
            recovery["finding_ids"], snapshots, start["at"], historical=historical)
    else:
        dependency_paths = []
    settlement = timestamp(settled_at) if settled_at else datetime.now(timezone.utc)
    require(timestamp(captures[1]["observed_at"]) <= settlement, "Retry settlement predates observation")
    for name in guarded_names(telemetry, value):
        if not name.endswith("-start.json") or name in {start_path.name, f"{recovery['phase_id']}-start.json"}:
            continue
        other = guarded_load(telemetry / name, value)
        if (other.get("phase") not in {"implement", "review-fix", "gate-fix"}
                or other.get("repo") not in {None, repo}
                or timestamp(other.get("at")) >= settlement):
            continue
        other_end_path = telemetry / name.replace("-start.json", "-end.json")
        require(guarded_exists(other_end_path, value), "Open writer overlaps the retry")
        other_end = guarded_load(other_end_path, value)
        finish = timestamp(other_end.get("repair_source", {}).get("observed_at", other_end.get("at")))
        require(finish <= timestamp(start["at"]), "Another writer overlaps the retry")
    if recovery.get("capsule_path"):
        capsule = guarded_load(recovery["capsule_path"], value)
        for field, p in (("capsule_sha256", recovery["capsule_path"]),
                         ("capsule_manifest_sha256", capsule["manifest_path"])):
            require(start.get(field) == end.get(field) == guarded_sha(p, value), "Retry capsule changed")
    require(final["head"] == partial["head"], "Retry changed Git HEAD")
    changed = source_names(value, repo).changed(partial, final)
    require(changed <= source_names(value, repo).keys(previous["scope"]), "Retry changed unowned source")
    patterns = value.get("write_scope", {}).get(repo, previous["scope"])
    require(all(in_scope(p, patterns, source_names(value, repo)) for p in changed),
            "Retry changed source outside write scope")
    return [str(guarded_resolve(p, value)) for p in
            (path, start_path, end_path, checkpoint, *recovery["artifact_hashes"], *dependency_paths)], author, recovery


def review_fix_next(contract_path, repo, capsule_path=None, blocked_phase_id=None, retry_phase_id=None, *,
                    failed_retry_phase_id=None):
    """Describe the next repo review repair without changing run state."""
    result = {"status": "blocked", "action": None, "role": None, "inputs": {}}
    try:
        if failed_retry_phase_id is not None:
            require(blocked_phase_id is None and retry_phase_id, "Continuation needs one failed retry and new ID")
            value = contract(contract_path)
            require_unreserved(value, contract_path, repo)
            audit = validate_history(contract_path, repo)
            events = history(Path(contract_path).parent / repo)
            require(events and audit["state_sha256"] == guarded_sha(events[-1][1], value),
                    "State changed during recovery inspection")
            declaration = prepare_repo_retry_continuation(
                contract_path, value, repo, events, failed_retry_phase_id, retry_phase_id, capsule_path)
            budget = review_budget_status(contract_path, repo)
            result.update(status="ready", action="spawn" if capsule_path else "resume", role="implementer",
                          budget=budget, recovery=declaration,
                          inputs={"state": str(events[-1][1]), "state_sha256": guarded_sha(events[-1][1], value),
                                  "review": events[-1][2]["review_path"],
                                  "current_author_agent_id": declaration["author_agent_id"]})
            return result
        if blocked_phase_id is not None or retry_phase_id is not None:
            value = contract(contract_path)
            require(repo in value["repos"], "Unknown recovery repo")
            require_unreserved(value, contract_path, repo)
            audit = validate_history(contract_path, repo)
            budget = review_budget_status(contract_path, repo)
            require(not budget["exhausted"], "Review-fix budget exhausted")
            require(budget["source_matches_state"], "Current source differs from blocked state")
            events = history(Path(contract_path).parent / repo)
            require(audit["state_sha256"] == budget["state_sha256"] == sha(events[-1][1]),
                    "State changed during recovery inspection")
            latest = events[-1][2]
            stale_inputs = [item.get("check_id") for item in check_input_status(value, repo, latest)
                            if item.get("status") == "stale"]
            require(not stale_inputs, "Stale check inputs: " + ", ".join(stale_inputs))
            scope = sorted(set(latest.get("scope", [])) | set(latest.get("source_scope", [])))
            current = state.capture(value["repo_paths"][repo], scope, latest.get("excludes", []),
                                    repo_read_excludes(value, repo), policies=read_policy(value))
            require(current == event_manifest(value, repo, latest),
                    "Current source capture differs from the blocked state")
            declaration = repo_partial_recovery(contract_path, value, repo, events, blocked_phase_id,
                                                retry_phase_id, capsule_path)
            findings = guarded_load(events[-2][2]["review_path"], value)["findings"]
            deferred = set(events[-2][2].get("deferred_finding_ids", []))
            budget.update(open_finding_ids=sorted(item["id"] for item in findings), open_findings=findings,
                          repair_finding_ids=declaration["finding_ids"], deferred_finding_ids=sorted(deferred),
                          findings_by_severity={severity: sum(item.get("severity") == severity for item in findings)
                                                for severity in ("Critical", "Warning", "Suggestion")})
            telemetry = Path(contract_path).parent / "telemetry"
            require(not guarded_exists(telemetry / f"{retry_phase_id}-end.json", value),
                    "Retry phase ID already used")
            for name in guarded_names(telemetry, value):
                if not name.endswith("-start.json"):
                    continue
                start = guarded_load(telemetry / name, value)
                require(start.get("phase_id") != retry_phase_id, "Retry phase ID already used")
                if start.get("repo") == repo and start.get("repair_recovery_path") and start.get("slice_id") is None:
                    other = guarded_load(start["repair_recovery_path"], value)
                    require(other.get("kind") != "ship-repo-partial-repair-recovery-v1"
                            or other.get("phase_id") != blocked_phase_id, "Partial repair already has a retry")
            result.update(status="ready", action="spawn" if capsule_path else "resume", role="implementer",
                          budget=budget, recovery=declaration,
                          inputs={"state": str(events[-1][1]), "state_sha256": sha(events[-1][1]),
                                  "review": events[-2][2]["review_path"], "current_author_agent_id":
                                  declaration["author_agent_id"]})
            return result
        summary = digest(contract_path, repo)
        require(summary["status"] == "ok", str(summary.get("errors", "Digest failed")))
        stale_inputs = [item.get("check_id") for item in summary.get("check_inputs", [])
                        if item.get("status") == "stale"]
        require(not stale_inputs, "Stale check inputs: " + ", ".join(stale_inputs))
        budget = review_budget_status(contract_path, repo)
        result["budget"] = budget
        require(Path(summary["artifacts"]["state"]).resolve() == Path(budget["state_path"]).resolve(),
                "State changed during inspection")
        value = contract(contract_path)
        require_unreserved(value, contract_path, repo)
        events = history(Path(contract_path).parent / repo)
        require(events and events[-1][1].resolve() == Path(budget["state_path"]).resolve()
                and sha(events[-1][1]) == budget["state_sha256"], "State changed during inspection")
        previous = events[-1][2]
        result["inputs"] = {"contract": str(Path(contract_path).resolve()), "state": budget["state_path"],
                            "state_sha256": budget["state_sha256"], "review": previous.get("review_path"),
                            "review_round": previous.get("latest_review_round"),
                            "repo_path": value["repo_paths"][repo], "baseline_dir": previous.get("baseline_dir"),
                            "source_manifest": previous.get("source_manifest"), "scope": previous.get("scope_path"),
                            "source_scope": previous.get("source_scope_path"), "matrix": previous.get("matrix_path"),
                            "scope_amendment": previous.get("scope_amendment_path"),
                            "deliverable_manifest": previous.get("deliverable_manifest_path"),
                            "deferred_finding_ids": previous.get("deferred_finding_ids", []),
                            "review_deferral_paths": previous.get("review_deferral_paths", []),
                            "amendments": [item["path"] for item in value.get("_amendments", [])]}
        require(previous.get("status") in {"needs-fix", "capped"}, "Expected needs-fix or capped state")
        if previous["status"] == "capped":
            require(len(events) > 1 and prior_lifecycle_event(events)[2].get("status") == "needs-fix",
                    "Capped state does not follow needs-fix")
        require(previous.get("review_path") and budget["open_finding_ids"], "Review findings are missing")
        require(budget["source_matches_state"], budget.get("next_step", "Source differs from the recorded state"))
        require(previous.get("scope_path"), "Missing scope_path")
        for field, recorded in (("scope_path", "scope"), ("source_scope_path", "source_scope")):
            path = previous.get(field, previous["scope_path"])
            expected = previous.get(recorded, previous.get("scope", []))
            require(scope_input(path, value) == sorted(expected), f"Stale {field}")
        if budget["exhausted"]:
            result.update(action="record-capped" if previous["status"] == "needs-fix" else "request-budget-decision",
                          blocker={"code": "budget-exhausted", "message": "Review-fix budget exhausted"})
            return result
        require(previous["status"] == "needs-fix", "Capped state requires an applied budget grant")
        require(not value.get("from_review"), "From-review requires author handoff")
        require(previous.get("matrix_path"), "Completion matrix is missing")
        author = previous.get("current_author_agent_id") or previous.get("original_agent_id")
        state.text(author, "current author")
        result["role"] = "implementer"
        result["inputs"]["current_author_agent_id"] = author
        telemetry = Path(contract_path).parent / "telemetry"
        for name in guarded_names(telemetry, value):
            if not name.endswith("-start.json"):
                continue
            start = guarded_load(telemetry / name, value)
            require(isinstance(start, dict), f"Invalid phase start: {name}")
            if (start.get("repo") == repo and start.get("phase") == "review-fix"
                    and start.get("action") == "review-fix" and start.get("slice_id") is None
                    and start.get("previous_state_path") == budget["state_path"]
                    and start.get("previous_state_sha256") == budget["state_sha256"]):
                end = telemetry / (name[:-len("-start.json")] + "-end.json")
                require(guarded_exists(end, value), f"Review repair phase is still open: {name}")
        if value.get("author_rotation", "resume") == "capsule":
            if not capsule_path:
                result["blocker"] = {"code": "capsule-required", "message": "Current author capsule is required"}
                return result
            require(value.get("telemetry_policy", {}).get("repair_phase_required"),
                    "Capsule handoff requires repair phase policy")
            paths = check_repair_capsule(contract_path, value, repo, capsule_path, events, author,
                                         previous["source_fingerprint"], require_local_manifest=True)
            result["inputs"].update(capsule=paths[0], capsule_manifest=paths[1])
            action = "spawn"
        else:
            action = "resume"
        latest = history(Path(contract_path).parent / repo)
        require(latest and latest[-1][1].resolve() == events[-1][1].resolve()
                and sha(latest[-1][1]) == budget["state_sha256"], "State changed during inspection")
        result.update(status="ready", action=action)
    except (ValueError, OSError, KeyError, TypeError) as error:
        result["blocker"] = {"code": "invalid-input", "message": str(error)}
    return result


def complete(contract_path, out):
    value = contract(contract_path)
    require_unreserved(value, contract_path)
    root = Path(contract_path).parent
    require(Path(out).resolve() == (root / "completion.json").resolve(), "Invalid completion path")
    repos = {}
    lineages = {}
    certified_state_hashes = {}
    paths = [contract_path]
    for applied in value.get("_amendments", []):
        paths.append(applied["path"])
    for repo in value["repos"]:
        check_related_budgets(value, repo, contract_path)
        events = history(root / repo)
        require(events and events[-1][2]["status"] == "verified", f"Repo not verified: {repo}")
        latest = events[-1][2]
        audit = validate_history(contract_path, repo, lineage_cache=lineages)
        require(audit["state_path"] == str(events[-1][1]) and audit["state_sha256"] == sha(events[-1][1]),
                "Completion state changed during history audit")
        certified_state_hashes[repo] = audit["state_sha256"]
        effective_limit, grants = audit["review_fix_limit"], audit["grants"]
        inherited_seals = {}
        for _, _, event in events:
            check_event_seals(value, repo, event, inherited_seals)
            inherited_seals = event.get("artifact_hashes", {})
        if latest.get("scope_amendment_path"):
            scope_amendment(contract_path, value, repo, latest["scope_amendment_path"], events,
                            manifest(value, repo, latest["initial_manifest"]))
        final = fresh(value, repo, latest["source_manifest"],
                      sorted(set(latest["scope"]) | set(latest["source_scope"])), latest["excludes"])
        # Revalidate prior repos after all consumers and checker activity.
        delivery, delivery_paths = deliverable_binding(value, repo, latest.get("deliverable_manifest_path"))
        paths += delivery_paths + recheck_pre_review(value, repo, latest, final, delivery)
        paths += check_slice_delivery(value, repo, latest.get("slice_gate_path"), latest.get("deliverable_manifest_path"))
        if delivery is not None:
            match_delivery_reference(state.load(absolute_file(latest["review_path"], value)), delivery)
        paths += check_set(value, repo, "required_gates", latest["gate_evidence_paths"], final, delivery=delivery)
        paths += assessment(value, repo, latest["assessment_path"], final,
                            manifest(value, repo, latest["initial_manifest"]), delivery=delivery)
        used = latest.get("review_fix_count", 0)
        grants_total = sum(item["additional_passes"] for item in grants)
        continuity = budget_continuity(value, repo, contract_path)
        carried_over = continuity["used_passes"] if continuity else historical_budget_used(grants)
        budget_summary = {"standard_limit": REVIEW_FIX_BUDGET,
                          "granted_additional_passes": grants_total,
                          "effective_limit": effective_limit, "used_passes": used,
                          "extra_passes_used": max(0, carried_over + used - REVIEW_FIX_BUDGET),
                          "grants": grants}
        if carried_over:
            budget_summary.update({"historical_used_passes": carried_over,
                                   "cumulative_used_passes": carried_over + used})
        if continuity:
            budget_summary.update({"historical_effective_limit": continuity["effective_limit"],
                                   "continuity": continuity})
        open_findings = []
        deferrals = [{**item, "scope": "repo"} for item in deferral_history(events, value)]
        if latest.get("review_path"):
            for finding in state.load(absolute_file(latest["review_path"]))["findings"]:
                open_findings.append({**finding, "scope": "repo",
                                      "review_acceptance_path": latest.get("review_acceptance_path")})
        slice_inputs = {}
        slices_root = root / repo / "slices"
        if slices_root.is_dir():
            for directory in sorted(p for p in slices_root.iterdir() if p.is_dir()):
                slice_events = history(directory)
                if not slice_events:
                    continue
                slice_latest = slice_events[-1][2]
                if has_bound_pre_review(value, repo) and slice_latest.get("status") == "accepted":
                    inputs = check_input_status(value, repo, slice_latest)
                    require(all(item["status"] == "verified" for item in inputs), "Completion slice check input is stale")
                    if inputs:
                        slice_inputs[directory.name] = inputs
                inherited = {}
                for _, _, event in slice_events:
                    check_event_seals(value, repo, event, inherited)
                    inherited = event.get("artifact_hashes", {})
                if slice_latest.get("review_path"):
                    paths.extend([str(slice_events[-1][1]), *slice_latest.get("artifact_hashes", {})])
                    for finding in state.load(absolute_file(slice_latest["review_path"]))["findings"]:
                        open_findings.append({**finding, "scope": "slice/" + directory.name,
                                              "review_acceptance_path": slice_latest.get("review_acceptance_path")})
                deferrals.extend({**item, "scope": "slice/" + directory.name}
                                 for item in deferral_history(slice_events, value))
        repos[repo] = {"source_fingerprint": final["fingerprint"], "state_path": str(events[-1][1]),
                       "review_budget": budget_summary, "open_findings": open_findings,
                       "gate_fix_budget": audit["gate_fix_budget"], "gate_fix_history_sha256": audit["history_sha256"]}
        if deferrals:
            repos[repo]["review_deferrals"] = deferrals
            for finding in open_findings:
                match = next((item for item in deferrals if item["active"] and item["scope"] == finding["scope"]
                              and item["finding_id"] == finding["id"]), None)
                if match:
                    finding["deferral"] = match
        if value.get("deliverables", {}).get(repo):
            deliveries = delivery_status(value, repo, latest, recheck=False)
            require(all(item["status"] == "verified" for item in deliveries), "Completion deliverable is stale")
            repos[repo]["deliverables"] = deliveries
        if value.get("external_stores"):
            inputs = check_input_status(value, repo, latest)
            require(all(item["status"] == "verified" for item in inputs), "Completion check input is stale")
            repos[repo]["check_inputs"] = inputs
            if slice_inputs:
                repos[repo]["slice_check_inputs"] = slice_inputs
        paths += [str(events[-1][1]), *latest["artifact_hashes"]]
    if value.get("telemetry_policy", {}).get("run_local_seals"):
        require_run_local(value, root, paths)
    replacements = all_setup_replacements(value, contract_path, lineage_cache=lineages)
    for replacement in replacements:
        paths.extend([replacement["closure_path"], *replacement["files"]])
    for repo, entry in repos.items():
        current = history(root / repo)
        require(current and str(current[-1][1]) == entry["state_path"]
                and sha(current[-1][1]) == certified_state_hashes[repo], "Completion state changed during checks")
    check_gate_sources_current(lineages)
    require(all_setup_replacements(value, contract_path, lineage_cache=lineages) == replacements,
            "Setup replacement changed during completion")
    seals = seal_files(paths, value)
    if value.get("external_stores"):
        confirm_completion_versions(value, repos)
    state.write_once(out, {"schema_version": VERSION, "run_id": value["run_id"],
                          "workflow": value["workflow"], "status": "completed",
                          "amendment": value.get("_amendment"),
                          "amendments": [dict(applied) for applied in value.get("_amendments", [])],
                          "at": datetime.now(timezone.utc).isoformat(), "repos": repos,
                          **({"setup_replacements": replacements} if replacements else {}),
                          "artifact_hashes": seals})


def slice_only_review_base(value, repo, contract_path, scope, baseline_dir, *, startup=None, slice_id=None):
    """Bind a review base to audited slices that predate repository lifecycle state."""
    declaration = value["original_review_base"]
    entries = [item for item in value.get("budget_continuity", [])
               if item.get("repo") == repo and item.get("slice_id") is not None]
    require(entries, "Slice-only review base needs predecessor slices")
    if len(entries) > 1:
        require("inherited_read_policy" in value,
                "Slice-only review with multiple sources needs a complete inherited read policy")
    names = source_names(value, repo)
    combined_policy = read_policy(value)
    supplied = {(root, path) for root, paths in combined_policy for path in paths}
    first_events, direct_states, direct_heads, slice_bases, seals = [], {}, {}, {}, []
    for item in entries:
        effective = with_read_policy(value, combined_policy)
        budget_continuity(effective, repo, contract_path, item["slice_id"])
        current = item
        visited = set()
        direct = True
        inherited = combined_policy
        later_base = None
        while current:
            source_policy = {"_read_policy": inherited}
            source = absolute_file(current.get("source_contract_path"), source_policy)
            source_id = state.relative_path(current.get("source_slice_id"))
            key = (guarded_resolve(source, source_policy), source_id)
            require(key not in visited, "Slice-only review base history cycle")
            visited.add(key)
            predecessor = with_read_policy(guarded_load(source, source_policy), inherited)
            if "inherited_read_policy" in value:
                required = {(root, path) for root, paths in declared_read_policy(predecessor) for path in paths}
                require(required <= supplied, "Inherited read policy omits a predecessor exclusion")
            inherited = read_policy(predecessor)
            combined_policy = read_policy(with_read_policy(value, (*combined_policy, *inherited)))
            predecessor = with_read_policy(predecessor, combined_policy)
            inherited = read_policy(predecessor)
            names = source_names(with_read_policy(value, combined_policy), repo)
            require(not guarded_history(source.parent / repo, predecessor),
                    "Slice-only review base requires a predecessor without repo state")
            audit = audit_slice_history(source, repo, source_id, inherited_policy=inherited, strict=True)
            expected_history = current.get("source_history_sha256")
            require(audit["state_sha256"] == current.get("source_state_sha256")
                    and (audit["history_sha256"] == expected_history or (not direct and expected_history is None)),
                    f"Slice-only history changed: {source_id}")
            events = guarded_history(source.parent / repo / "slices" / source_id, predecessor)
            first, latest = events[0][2], events[-1][2]
            schedule_ref = predecessor.get("slice_schedules", {}).get(repo)
            require(isinstance(schedule_ref, dict), f"Slice-only predecessor lacks a schedule: {source_id}")
            schedule_path = absolute_file(schedule_ref.get("path"), predecessor)
            require(guarded_sha(schedule_path, predecessor) == schedule_ref.get("sha256"),
                    f"Slice-only predecessor schedule changed: {source_id}")
            schedule = guarded_load(schedule_path, predecessor)
            require(isinstance(schedule, dict) and schedule.get("schema_version") == VERSION
                    and schedule.get("approved") is True
                    and schedule.get("run_id") == predecessor.get("run_id") and schedule.get("repo") == repo,
                    f"Slice-only predecessor schedule is not approved: {source_id}")
            state.text(schedule.get("approved_by"), "slice-only predecessor schedule approver")
            timestamp(schedule.get("approved_at"))
            items = [entry for entry in schedule.get("slices", []) if entry.get("id") == source_id]
            require(len(items) == 1 and isinstance(items[0].get("write_scope"), list),
                    f"Slice-only predecessor has no unique scope: {source_id}")
            previous_touched = set()
            for _, _, event in events:
                event_paths = event.get("touched")
                require(isinstance(event_paths, list) and all(isinstance(path, str) for path in event_paths),
                        f"Slice-only predecessor has invalid touched paths: {source_id}")
                event_touched = names.keys(event_paths)
                require(event.get("schedule_sha256") == schedule_ref["sha256"]
                        and event.get("base_manifest") == first.get("base_manifest")
                        and previous_touched <= event_touched
                        and all(in_scope(path, items[0]["write_scope"], names) for path in event_paths),
                        f"Slice-only predecessor scope or base changed: {source_id}")
                previous_touched = event_touched
            first_events.append((timestamp(first["at"]), source, first, predecessor))
            current_manifest = event_manifest(predecessor, repo, latest)
            first_base = manifest(predecessor, repo, first["base_manifest"])
            require(current_manifest["head"] == first_base["head"],
                    f"Slice-only predecessor HEAD changed during work: {source_id}")
            for _, _, event in events:
                for field in ("base_manifest", "source_manifest"):
                    artifact = absolute_file(event.get(field), predecessor)
                    require(event.get("artifact_hashes", {}).get(str(artifact)) == guarded_sha(artifact, predecessor),
                            f"Slice-only {field} lacks a valid history seal: {source_id}")
                require(manifest(predecessor, repo, event["base_manifest"])["head"] == first_base["head"]
                        and event_manifest(predecessor, repo, event)["head"] == first_base["head"],
                        f"Slice-only predecessor HEAD changed during work: {source_id}")
            current_files = names.files(current_manifest["files"])
            touched = names.keys(latest.get("touched", []))
            require(touched <= current_files.keys(), f"Slice-only source lacks touched files: {source_id}")
            if later_base is not None:
                later_files = names.files(later_base["files"])
                require(later_base["head"] == current_manifest["head"],
                        f"Slice-only predecessor HEAD differs at handoff: {source_id}")
                require(all(path in later_files and later_files[path] == current_files[path] for path in touched),
                        f"Slice-only predecessor source differs at handoff: {source_id}")
            anchor = next((event for _, _, event in reversed(events)
                           if event.get("status") in {"implemented", "edited-unverified"}), None)
            require(anchor is not None, f"Slice-only history lacks an implementation anchor: {source_id}")
            anchor_files = names.files(event_manifest(predecessor, repo, anchor)["files"])
            require(all(current_files[path] == anchor_files.get(path, state.MISSING) for path in touched),
                    f"Slice-only predecessor has unrecorded changes: {source_id}")
            if direct:
                direct_states[item["slice_id"]] = {path: current_files[path] for path in touched}
                direct_heads[item["slice_id"]] = current_manifest["head"]
                direct = False
            else:
                require(touched <= direct_states[item["slice_id"]].keys(),
                        f"Slice-only successor omits predecessor paths: {source_id}")
            seals.extend((str(source), audit["state_path"], str(schedule_path), first["base_manifest"],
                          latest["source_manifest"]))
            prior = [entry for entry in predecessor.get("budget_continuity", [])
                     if entry.get("repo") == repo and entry.get("slice_id") == source_id]
            require(len(prior) <= 1, "Duplicate slice-only predecessor continuity")
            later_base = first_base
            if not prior:
                slice_bases[item["slice_id"]] = later_base
            current = prior[0] if prior else None
    value = with_read_policy(value, combined_policy)
    names = source_names(value, repo)
    direct_states = {identifier: names.files(files) for identifier, files in direct_states.items()}
    _, first_source, first, first_value = min(first_events, key=lambda entry: entry[0])
    first_value = with_read_policy(first_value, combined_policy)
    initial_path = absolute_file(first.get("base_manifest"), first_value)
    require(guarded_resolve(initial_path, first_value) == guarded_resolve(declaration.get("initial_manifest"), value),
            "Slice-only review base differs from earliest slice base")
    initial = manifest(first_value, repo, initial_path)
    initial_files = names.files(initial["files"])
    expected = {}
    owners = {}
    for identifier, paths in direct_states.items():
        require(slice_bases[identifier]["head"] == initial["head"],
                f"Slice-only bases use different HEAD revisions: {identifier}")
        require(direct_heads[identifier] == initial["head"],
                f"Slice-only predecessor HEAD changed: {identifier}")
        slice_files = names.files(slice_bases[identifier]["files"])
        for path, file_state in paths.items():
            require(path not in owners, f"Slice-only path has multiple owners: {path}")
            require(path in initial_files, f"Slice-only base lacks path: {path}")
            require(path in slice_files and slice_files[path] == initial_files[path],
                    f"Slice-only bases disagree for path: {path}")
            owners[path] = identifier
            expected[path] = file_state
    changed = {path for path, file_state in expected.items() if initial_files[path] != file_state}
    if scope is not None:
        scope_keys = names.keys(scope)
        required = changed if slice_id is None else {path for path in changed if owners[path] == slice_id}
        require(required <= scope_keys, "Review omits predecessor changes: " + ", ".join(sorted(required - scope_keys)))
        require(scope_keys <= initial_files.keys(), "Slice-only base lacks full review scope")
    else:
        scope_keys = changed
    baseline = guarded_resolve(baseline_dir, value)
    require(baseline == guarded_resolve(declaration.get("first_touch_baseline"), value)
            and baseline.is_relative_to(guarded_resolve(first_source.parent, first_value)),
            "Slice-only baseline must belong to the earliest predecessor")
    for path in sorted(scope_keys):
        record = state.baseline_record(Path(value["repo_paths"][repo]), baseline, path,
                                       guard=lambda name: guard_path(name, value))
        require(record is not None and record.get("state") == initial_files[path]
                and state.file_state(state.safe_path(baseline, record["path"],
                                                    guard=lambda name: guard_path(name, value))) == record["state"],
                f"Slice-only first-touch record differs: {path}")
    if startup is not None:
        require(startup["head"] == initial["head"], "Successor startup HEAD differs from slice history")
        actual = names.files(startup["files"])
        for path in scope_keys:
            require(actual.get(path, state.MISSING) == expected.get(path, initial_files[path]),
                    f"Successor startup differs from slice history: {path}")
    return seals, owners, changed


def successor_review_base(value, repo, contract_path, scope, baseline_dir, *, startup=None, lineage_cache=None):
    """Bind a successor's review to the predecessor's audited first-touch base."""
    declaration = value.get("original_review_base")
    if declaration is None:
        return []
    require(isinstance(declaration, dict), "Invalid original review base")
    if declaration.get("repo") != repo:
        return []
    continuity = [item for item in value.get("budget_continuity", [])
                  if item.get("repo") == repo and item.get("slice_id") is None]
    if not continuity:
        seals, _, _ = slice_only_review_base(value, repo, contract_path, scope, baseline_dir, startup=startup)
        return seals
    require(len(continuity) == 1 and "recovery_sources" not in continuity[0],
            "Original review base needs one audited repository predecessor")
    item = continuity[0]
    source = absolute_file(item.get("source_contract_path"), value)
    audit = predecessor_review_audit(value, repo, source, lineage_cache)
    require(audit["state_sha256"] == item.get("source_state_sha256")
            and audit["history_sha256"] == item.get("source_history_sha256"),
            "Original review base predecessor history changed")
    predecessor = with_read_policy(guarded_load(source, value), read_policy(value))
    latest = guarded_load(audit["state_path"], predecessor)
    initial_path = absolute_file(latest.get("initial_manifest"), predecessor)
    declared_initial = absolute_file(declaration.get("initial_manifest"), value)
    require(guarded_resolve(declared_initial, value) == guarded_resolve(initial_path, predecessor),
            "Original review base initial manifest differs from predecessor")
    historical_baseline = guarded_resolve(latest.get("baseline_dir"), predecessor)
    require(guarded_resolve(declaration.get("first_touch_baseline"), value) == historical_baseline
            and guarded_resolve(baseline_dir, value) == historical_baseline,
            "Original review base baseline differs from predecessor")
    initial = manifest(predecessor, repo, initial_path)
    historical = event_manifest(predecessor, repo, latest)
    names = source_names(predecessor, repo)
    historical_scope = names.keys(latest.get("scope", []))
    historical_changes = names.changed(initial, historical)
    changed = historical_changes & historical_scope
    if startup is not None:
        require(scope is not None, "Successor startup requires a declared scope")
        scope_keys = names.keys(scope)
        unowned = (historical_changes - historical_scope) & scope_keys
        require(not unowned, "Successor scope claims unowned predecessor changes: " + ", ".join(sorted(unowned)))
        startup_files = names.files(startup["files"])
        historical_files = names.files(historical["files"])
        drift = {name for name in scope_keys
                 if startup_files.get(name, state.MISSING) != historical_files.get(name, state.MISSING)}
        require(not drift, "Successor startup differs from predecessor on scoped paths: " + ", ".join(sorted(drift)))
    events = history(source.parent / repo, predecessor)
    anchor = next((event for _, _, event in reversed(events)
                   if event.get("status") in {"implemented", "edited-unverified"}), None)
    require(anchor is not None or not changed, "Predecessor changes lack a recorded implementation")
    if anchor is not None:
        anchor_files = names.files(event_manifest(predecessor, repo, anchor)["files"])
        historical_files = names.files(historical["files"])
        for name in historical_scope:
            require(anchor_files.get(name, state.MISSING) == historical_files.get(name, state.MISSING),
                    f"Predecessor path has unrecorded changes after the last repair: {name}")
    if scope is not None:
        missing = changed - names.keys(scope)
        require(not missing, "Review omits predecessor changes: " + ", ".join(sorted(missing)))
    initial_files = names.files(initial["files"])
    for name in sorted(names.keys(scope) if scope is not None else changed):
        record = state.baseline_record(Path(predecessor["repo_paths"][repo]), historical_baseline, name,
                                       guard=lambda path: guard_path(path, predecessor))
        require(record is not None and record.get("state") == initial_files.get(name, state.MISSING)
                and state.file_state(state.safe_path(historical_baseline, record["path"],
                                                    guard=lambda path: guard_path(path, predecessor))) == record["state"],
                f"Original review base first-touch record differs: {name}")
    return [str(source), audit["state_path"], str(initial_path), latest["source_manifest"]]


def packet(contract_path, repo, scope_path, baseline_dir, out):
    value = contract(contract_path)
    require_unreserved(value, contract_path, repo)
    require(repo in value["repos"], "Unknown packet repo")
    scope = scope_input(Path(scope_path).absolute(), value)
    successor_review_base(value, repo, contract_path, scope, baseline_dir)
    directory = Path(out)
    require(directory.is_absolute() and guard_path(directory, value).resolve().is_relative_to(Path(contract_path).parent.resolve()),
            "Review packet must remain in run directory")
    require(not directory.exists(), "Review packet directory already exists")
    events = history(Path(contract_path).parent / repo)
    previous_state = events[-1][2] if events else {}
    source_scope = sorted(set(scope) | set(previous_state.get("source_scope", [])))
    excludes = previous_state.get("excludes", [])
    read_excludes = repo_read_excludes(value, repo)
    current = state.capture(value["repo_paths"][repo], source_scope, excludes, read_excludes,
                            policies=read_policy(value))
    changes = state.delta(value["repo_paths"][repo], baseline_dir, scope)
    state.match(current, state.capture(value["repo_paths"][repo], source_scope, excludes, read_excludes,
                                       policies=read_policy(value)))
    reviews = [e[2] for e in events if e[2]["status"] in {"needs-fix", "reviewed"}
               and not e[2].get("budget_grant_applied") and not e[2].get("deferral_applied")
               and not e[2].get("fix_requirement_amendment_applied")]
    previous = manifest(value, repo, reviews[-1]["source_manifest"]) if reviews else None
    changed = sorted(source_names(value, repo).changed(previous, current)
                     if previous else current["files"])
    state.write_once(directory / "source.json", current)
    state.write_once(directory / "delta.json", changes)
    index = {
        "schema_version": VERSION, "run_id": value["run_id"], "repo": repo,
        "source_manifest": str(directory / "source.json"), "delta_path": str(directory / "delta.json"),
        "scope": scope, "changed_since_review": changed, "criteria": criteria_for(value, repo),
        "required_passes": value["required_passes"][repo],
        "prior_reviews": [r["review_path"] for r in reviews],
        "open_findings": state.load(reviews[-1]["review_path"])["findings"] if reviews else [],
    }
    recovery = pending_slice_recovery(events)
    if recovery:
        index["slice_repair_recovery_path"] = recovery["slice_repair_recovery_path"]
        index["applied_path"] = recovery["applied_path"]
    if value.get("original_review_base", {}).get("repo") == repo:
        index["artifact_hashes"] = seal_files([contract_path, index["source_manifest"], index["delta_path"]], value)
    state.write_once(directory / "index.json", index)


def successor_review_packet(value, repo, contract_path, scope, baseline_dir, final, review_result):
    path = run_local_evidence_path(review_result.get("packet_path"), Path(contract_path).parent, value,
                                   "Successor review packet")
    require(guarded_sha(path, value) == review_result.get("packet_sha256"), "Successor review packet hash mismatch")
    index = guarded_load(path, value)
    bound(value, repo, index)
    require(index.get("scope") == scope, "Successor review packet scope differs from review")
    source_path = absolute_file(index.get("source_manifest"), value)
    delta_path = absolute_file(index.get("delta_path"), value)
    require(source_path.parent == path.parent and delta_path.parent == path.parent,
            "Successor review packet files must share its directory")
    expected = {str(contract_path), str(source_path), str(delta_path)}
    seals = index.get("artifact_hashes")
    require(isinstance(seals, dict) and expected <= seals.keys(), "Successor review packet lacks file seals")
    check_seals(seals, value)
    state.match_source(manifest(value, repo, source_path), final, repo_read_excludes(value, repo))
    require(guarded_load(delta_path, value) == state.delta(value["repo_paths"][repo], baseline_dir, scope),
            "Successor review packet delta differs from first-touch source")
    return [str(path), str(source_path), str(delta_path)]


def record_evidence(contract_path, repo, request_path, out):
    value = contract(contract_path)
    record = guarded_load(absolute_file(request_path, value), value)
    return record_evidence_record(contract_path, repo, record, out)


def prepare_evidence_record(contract_path, repo, record):
    """Validate one evidence record and seal its artifacts without writing it yet."""
    value = contract(contract_path)
    require_unreserved(value, contract_path, repo)
    require(repo in value["repos"], "Unknown evidence repo")
    require(isinstance(record, dict), "Evidence input must be an object")
    prepared = dict(record)
    require(not {"repo_repair_start_sha256", "repo_repair_recorded_at"} & prepared.keys(),
            "Repo recovery evidence binding is generated by the helper")
    if any(key in prepared for key in ("schema_version", "run_id", "repo")):
        bound(value, repo, prepared)
    prepared.update(schema_version=VERSION, run_id=value["run_id"], repo=repo)
    claims = prepared.get("claims", [])
    require(claims, "Evidence needs claims")
    unique_ids(claims, "evidence claims")
    claimed = {c["id"] for c in claims}
    added = [criterion for registration in value.get("_fix_amendments", [])
             for criterion in registration["criteria"] if criterion["id"] in claimed]
    if added:
        require(len(added) == 1 and claimed == {added[0]["id"]},
                "Added requirements need separate evidence records")
        require(repo in added[0]["repos"], "Added requirement does not belong to this repo")
        bind_amended_dependencies(value, repo, prepared, added[0])
    suffixes = [requirement_amendment_suffix(value, identifier) for identifier in claimed
                if requirement_amendment_suffix(value, identifier)]
    if suffixes:
        suffix = set.intersection(*suffixes)
        require(prepared.get("amendment_sha256") in suffix, "Evidence lacks amendment binding")
    prepared["criterion_id"] = claims[0]["id"]
    final = manifest(value, repo, prepared["after_manifest"])
    state.evidence(prepared, final, repo_read_excludes(value, repo), guard=lambda p: guard_path(p, value),
                   loader=lambda p: guarded_load(p, value), file_check=lambda p: bool(absolute_file(p, value)))
    for path in prepared["artifact_paths"]:
        absolute_file(path, value)
    execution_binding(prepared, value)
    validate_input_binding(value, repo, prepared)
    validate_delivery_reference(value, repo, prepared)
    prepared["artifact_hashes"] = seal_files([
        prepared["before_manifest"], prepared["after_manifest"], *prepared["artifact_paths"]], value)
    if added:
        validate_added = amended_execution_binding if added[0]["kind"] == "empirical" else amended_static_binding
        validate_added(value, repo, prepared, added[0])
    events = history(Path(contract_path).parent / repo, value)
    pending = pending_repo_recovery(contract_path, value, repo, events)
    if pending:
        prepared["repo_repair_start_sha256"] = guarded_sha(pending[0], value)
        prepared["repo_repair_recorded_at"] = datetime.now(timezone.utc).isoformat()
    if "recovery_observation_phase_id" in prepared:
        require(pending and len(claimed) == 1, "Recovery observation needs one reserved finding")
        repo_retry_observation_paths(value, repo, prepared, next(iter(claimed)), pending[0])
    return prepared


def record_evidence_record(contract_path, repo, record, out):
    prepared = prepare_evidence_record(contract_path, repo, record)
    value = contract(contract_path)
    output = guarded_resolve(out, value)
    require(output.is_relative_to(guarded_resolve(contract_path, value).parent),
            "Evidence must remain in run directory")
    state.write_once(output, prepared, pinned=True)
    return prepared


def resolve_batch_record(entry):
    """Turn one batch entry into an evidence record dict (from-file or inline fields)."""
    require(isinstance(entry, dict), "Batch evidence record must be an object")
    if "file" in entry or "from_file" in entry:
        source = entry.get("file", entry.get("from_file"))
        return state.load(absolute_file(source))
    if "record" in entry:
        require(isinstance(entry["record"], dict), "Batch evidence record.record must be an object")
        return entry["record"]
    claim_id = entry.get("claim_id")
    claim_assertion = entry.get("claim_assertion")
    require(claim_id and claim_assertion,
            "Batch evidence needs file/record or claim_id/claim_assertion")
    record = {"claims": [{"id": claim_id, "assertion": claim_assertion}]}
    for key in ("kind", "producer", "status", "command", "exit_code", "assertion",
                "environment", "data_scope", "before_manifest", "after_manifest", "reason"):
        if entry.get(key) is not None:
            record[key] = entry[key]
    artifacts = entry.get("artifact_paths") or entry.get("artifact") or entry.get("artifacts")
    if artifacts:
        require(isinstance(artifacts, list), "Batch evidence artifacts must be a list")
        record["artifact_paths"] = artifacts
    return record


def record_evidence_batch(contract_path, records, stop_on_fail=False):
    """Validate every batch record before writing any of them; no silent partial success."""
    require(isinstance(records, list) and records, "Batch evidence needs a non-empty records array")
    results, prepared, failed = [], [], False
    for index, entry in enumerate(records):
        identifier = entry.get("id") if isinstance(entry, dict) else None
        try:
            require(isinstance(entry, dict), "Batch evidence record must be an object")
            repo = entry.get("repo")
            require(isinstance(repo, str) and repo, "Batch evidence record needs repo")
            out = entry.get("out")
            require(isinstance(out, str) and Path(out).is_absolute(),
                    "Batch evidence record needs an absolute out path")
            value = contract(contract_path)
            output = guarded_resolve(out, value)
            require(output.is_relative_to(guarded_resolve(contract_path, value).parent),
                    "Evidence must remain in run directory")
            require(not guarded_exists(output, value), f"Evidence output already exists: {out}")
            record = resolve_batch_record(entry)
            identifier = record.get("criterion_id") or \
                (record["claims"][0]["id"] if isinstance(record.get("claims"), list) and record["claims"] else None)
            prepared_record = prepare_evidence_record(contract_path, repo, record)
            identifier = prepared_record["criterion_id"]
            prepared.append((output, prepared_record))
            results.append({"id": identifier, "status": "ok", "path": out, "error": None})
        except (ValueError, OSError, KeyError, TypeError) as error:
            failed = True
            results.append({"id": identifier or (entry.get("repo") if isinstance(entry, dict) else None)
                            or f"record-{index}",
                            "status": "failed",
                            "path": entry.get("out") if isinstance(entry, dict) else None,
                            "error": str(error)})
            if stop_on_fail:
                break
    for out, record in prepared:
        state.write_once(out, record, pinned=True)
    return results, not failed


def phase(contract_path, request_path, out):
    return phase_from_record(contract_path, state.load(absolute_file(request_path)), out)


def phase_from_flags(contract_path, out, *, phase_id, phase, event, repo=None, status=None,
                     end_reason=None, agent_id=None, round=None, attempt=None, session_id=None, at=None,
                     action=None, previous_state_path=None, previous_state_sha256=None,
                     checkpoint_path=None, capsule_path=None, slice_id=None, gate_results=None,
                     tool_use_id=None, repair_recovery_path=None, recovery_phase_id=None, finding_id=None):
    record = {"phase_id": phase_id, "phase": phase, "event": event, "repo": repo,
              "at": at or datetime.now(timezone.utc).isoformat()}
    for key, value in (("status", status), ("end_reason", end_reason), ("agent_id", agent_id),
                       ("round", round), ("attempt", attempt), ("session_id", session_id), ("action", action),
                       ("previous_state_path", previous_state_path),
                       ("previous_state_sha256", previous_state_sha256),
                       ("checkpoint_path", checkpoint_path), ("capsule_path", capsule_path), ("slice_id", slice_id),
                       ("tool_use_id", tool_use_id), ("repair_recovery_path", repair_recovery_path),
                       ("recovery_phase_id", recovery_phase_id), ("finding_id", finding_id)):
        if value is not None:
            record[key] = value
    if gate_results is not None:
        record["gate_results"] = gate_results
    return phase_from_record(contract_path, record, out)


def phase_from_record(contract_path, record, out):
    access = phase_events.PhaseAccess(
        bound=bound,
        check_related_budgets=check_related_budgets,
        checked_slice_schedule=checked_slice_schedule,
        contract=contract,
        event_manifest=event_manifest,
        fresh=fresh,
        history=history,
        pending_repo_recovery=pending_repo_recovery,
        repo_retry_dependency_snapshots=repo_retry_dependency_snapshots,
        repo_retry_evidence_context=repo_retry_evidence_context,
        require_unreserved=require_unreserved,
        review_fix_next=review_fix_next,
        seal_files=seal_files,
        slice_capture_paths=slice_capture_paths,
        timestamp=timestamp,
        validate_history=validate_history,
        guarded_load=guarded_load,
        guarded_names=guarded_names,
        guarded_sha=guarded_sha,
        guarded_exists=guarded_exists)
    recorder = phase_events.PhaseRecorder(state, _artifact_access, slicer, VERSION, END_REASONS, access)
    return recorder.phase_from_record(contract_path, record, out)


def digest(contract_path, repo, verbose=False):
    """Read-only status and proof digest for one repo; never writes run artifacts."""
    summary = {"repo": repo, "run_id": None, "status": "ok", "current_status": None,
               "next_transitions": [], "remaining_findings": [],
               "artifacts": {"contract": str(Path(contract_path).resolve()),
                             "state": None, "review": None, "assessment": None,
                             "telemetry_count": 0, "sealed_count": 0},
               "checks": {}, "review_budget": None, "gate_fix_budget": None}
    errors = {}
    try:
        raw = state.load(absolute_file(contract_path))
        closure_path = guard_path(Path(contract_path).absolute().parent / "setup-replacement.json", raw)
        if closure_path.is_file():
            closure = state.load(closure_path)
            successor_path = absolute_file(closure.get("successor_contract_path"), raw)
            successor = with_read_policy(state.load(successor_path), read_policy(raw))
            replacements = replacement_chain(successor, successor_path)
            require(replacements and Path(replacements[0]["contract_path"]).resolve() == Path(contract_path).resolve(),
                    "Invalid replacement successor")
            require(repo in raw.get("repos", []), "Unknown digest repo")
            summary.update(run_id=raw["run_id"], current_status="replaced",
                           setup_replacements=replacements[:1])
            summary["checks"]["replacement"] = "passed"
            return summary
        value = contract(contract_path)
        summary["run_id"] = value["run_id"]
        if value.get("_setup_replacements"):
            summary["setup_replacements"] = value["_setup_replacements"]
        require(repo in value["repos"], "Unknown digest repo")
        summary["checks"]["contract"] = "passed"
    except (ValueError, OSError, KeyError, TypeError) as error:
        summary["checks"]["contract"] = "failed"
        summary["status"] = "failed"
        summary["errors"] = {"contract": str(error)}
        return summary
    directory = Path(contract_path).parent / repo
    try:
        events = history(directory)
        inherited = {}
        for _, _, event in events:
            bound(value, repo, event)
            check_event_seals(value, repo, event, inherited)
            inherited = event.get("artifact_hashes", {})
        summary["checks"]["history"] = "passed"
    except (ValueError, OSError, KeyError, TypeError) as error:
        summary["checks"]["history"] = "failed"
        summary["status"] = "failed"
        summary["errors"] = {"history": str(error)}
        return summary
    telemetry = Path(contract_path).parent / "telemetry"
    telemetry_paths = (sorted(str(path.resolve()) for path in telemetry.glob("*.json"))
                       if telemetry.is_dir() else [])
    sealed = set()
    for _, _, event in events:
        sealed.update(event.get("artifact_hashes", {}))
    latest = events[-1][2] if events else None
    latest_path = events[-1][1] if events else None
    summary["artifacts"].update({
        "state": str(latest_path.resolve()) if latest_path else None,
        "review": (latest or {}).get("review_path"),
        "assessment": (latest or {}).get("assessment_path"),
        "telemetry_count": len(telemetry_paths),
        "sealed_count": len(sealed),
    })
    status = latest.get("status") if latest else "uninitialized"
    summary["current_status"] = status
    if value.get("deliverables", {}).get(repo):
        summary["deliverables"] = delivery_status(value, repo, latest)
        if any(row["status"] == "stale" for row in summary["deliverables"]):
            summary["status"] = "failed"
            errors["deliverables"] = "A published deliverable differs from its bound version"
    try:
        if latest and value.get("external_stores"):
            summary["check_inputs"] = check_input_status(value, repo, latest)
        declaration = value.get("slice_schedules", {}).get(repo)
        if declaration and has_bound_pre_review(value, repo):
            schedule, _ = checked_slice_schedule(value, repo, declaration["path"])
            summary["slices"] = {}
            for item in schedule["slices"]:
                slice_events = history(directory / "slices" / item["id"], value)
                current = slice_events[-1][2] if slice_events else {}
                summary["slices"][item["id"]] = {"status": current.get("status", "pending"),
                                                 "deliverables": delivery_status(value, repo, current, slice_item=item),
                                                 "check_inputs": check_input_status(value, repo, current)}
            if any(row["status"] == "stale" for section in summary["slices"].values()
                   for row in section["deliverables"] + section["check_inputs"]):
                summary["status"] = "failed"
                errors["slices"] = "A slice has stale published deliverables or check inputs"
    except (ValueError, OSError, KeyError, TypeError) as error:
        summary["status"] = "failed"
        errors["bindings"] = str(error)
    try:
        lineage = GateFixLineage(value, repo)
        limit, grants = review_budget(events, contract_path, value, repo, gate_lineage=lineage)
        replacements = collect_setup_replacements(value, contract_path, repo, lineage=lineage)
        if replacements:
            summary["setup_replacements"] = replacements
        summary["gate_fix_budget"] = lineage.summary((latest or {}).get("gate_fix_count", 0))
        used = latest.get("review_fix_count", 0) if latest else 0
        continuity = budget_continuity(value, repo, contract_path)
        carried_over = continuity["used_passes"] if continuity else historical_budget_used(grants)
        budget_summary = {"limit": limit, "used": used,
                          "remaining": max(0, limit - used), "grants": len(grants)}
        reservation = pending_repo_recovery(contract_path, value, repo, events)
        if reservation:
            budget_summary.update(repo_recovery_reservation_status(contract_path, value, reservation))
            budget_summary["remaining"] = max(0, budget_summary["remaining"] - 1)
        if carried_over:
            budget_summary.update({"historical_used": carried_over,
                                   "cumulative_used": carried_over + used})
        if continuity:
            budget_summary["continuity"] = continuity
        summary["review_budget"] = budget_summary
        if verbose:
            summary["review_budget"]["grant_details"] = grants
        summary["checks"]["budget"] = "passed"
    except (ValueError, OSError, KeyError, TypeError) as error:
        summary["checks"]["budget"] = "failed"
        summary["status"] = "failed"
        errors["budget"] = str(error)
    if status == "uninitialized":
        summary["next_transitions"] = ["initialized"]
    elif status == "capped" and len(events) >= 2 and prior_lifecycle_event(events)[2].get("status"):
        summary["next_transitions"] = sorted({prior_lifecycle_event(events)[2]["status"]} | TERMINAL)
        if (prior_lifecycle_event(events)[2].get("status") == "needs-fix" and latest.get("review_fix_count", 0)
                >= latest.get("review_fix_limit", REVIEW_FIX_BUDGET)):
            summary["next_transitions"].append("reviewed-with-findings")
    else:
        summary["next_transitions"] = sorted(TRANSITIONS.get(status, set()) | TERMINAL)
    context = latest
    if latest and latest.get("status") == "capped" and len(events) >= 2:
        context = prior_lifecycle_event(events)[2]
    review_path = context.get("review_path") if context else None
    if review_path:
        try:
            review_record = state.load(absolute_file(review_path))
            review_manifest = manifest(value, repo, context["source_manifest"])
            prior = [state.load(absolute_file(e[2]["review_path"])) for e in events
                     if e[2].get("status") in {"needs-fix", "reviewed"}
                     and not e[2].get("budget_grant_applied")
                     and not e[2].get("deferral_applied")
                     and e[2].get("review_path") and e[2]["review_path"] != review_path]
            state.findings(review_record, repo, review_record.get("round"), review_manifest, prior)
            summary["remaining_findings"] = sorted(item["id"] for item in review_record.get("findings", []))
            summary["checks"]["findings"] = "passed" if summary["remaining_findings"] else "empty"
            if verbose:
                summary["findings"] = review_record.get("findings", [])
        except (ValueError, OSError, KeyError, TypeError) as error:
            summary["checks"]["findings"] = "failed"
            summary["status"] = "failed"
            errors["findings"] = str(error)
    else:
        summary["checks"]["findings"] = "empty"
    evidence = {}
    if latest:
        try:
            final = manifest(value, repo, latest["source_manifest"])
            initial = manifest(value, repo, latest["initial_manifest"])
            additions = value.get("_fix_amendments", [])
            def artifact_contract(field):
                source = next((event for _, _, event in events if event.get(field) == latest.get(field)), latest)
                applicable = [item for item in additions if timestamp(item["at"]) <= timestamp(source["at"])]
                excluded = {criterion["id"] for item in additions if item not in applicable
                            for criterion in item["criteria"]}
                return {**value, "criteria": [item for item in value["criteria"] if item["id"] not in excluded],
                        "_fix_amendments": applicable}
            if latest.get("matrix_path"):
                matrix(artifact_contract("matrix_path"), repo, latest["matrix_path"], final)
                evidence["matrix"] = "passed"
            delivery = None
            if latest.get("deliverable_manifest_path") and staged_deliverables(value, repo):
                delivery = artifact_reference(latest["deliverable_manifest_path"])
            if latest.get("pre_review_evidence_paths"):
                check_set(value, repo, "pre_review_checks", latest["pre_review_evidence_paths"], final, delivery=delivery)
                evidence["pre_review_checks"] = "passed"
            if latest.get("gate_evidence_paths"):
                check_set(value, repo, "required_gates", latest["gate_evidence_paths"], final, delivery=delivery)
                evidence["required_gates"] = "passed"
            if latest.get("assessment_path"):
                assessment(artifact_contract("assessment_path"), repo, latest["assessment_path"], final, initial,
                           delivery=delivery)
                evidence["assessment"] = "passed"
            if latest.get("scope_amendment_path"):
                scope_amendment(contract_path, value, repo, latest["scope_amendment_path"], events, initial)
                evidence["scope_amendment"] = "passed"
            summary["checks"]["evidence"] = "passed" if evidence else "empty"
            assessed = artifact_contract("assessment_path") if latest.get("assessment_path") else {"criteria": []}
            assessed_ids = {item["id"] for item in assessed["criteria"]}
            added_ids = {criterion["id"] for item in additions for criterion in item["criteria"]}
            pending = sorted(item["id"] for item in criteria_for(value, repo)
                             if item["id"] in added_ids and item["id"] not in assessed_ids)
            if pending and additions:
                summary["pending_requirements"] = pending
                summary["checks"]["evidence"] = "pending"
        except (ValueError, OSError, KeyError, TypeError) as error:
            summary["checks"]["evidence"] = "failed"
            summary["status"] = "failed"
            errors["evidence"] = str(error)
    else:
        summary["checks"]["evidence"] = "empty"
    if verbose:
        summary["evidence"] = evidence
        summary["artifacts"]["states"] = [str(path.resolve()) for _, path, _ in events]
        summary["artifacts"]["sealed"] = sorted(sealed)
        summary["artifacts"]["telemetry"] = telemetry_paths
        summary["events"] = [{"path": str(path.resolve()), "status": event.get("status"),
                              "artifacts": len(event.get("artifact_hashes", {}))}
                             for _, path, event in events]
    if errors:
        summary["errors"] = errors
    return summary


def digest_all_repos(contract_path, verbose=False):
    """Read-only digest for every repo in the contract in one process; never writes run artifacts."""
    result = {"run_id": None, "status": "failed", "repos": {}, "checks": {}, "summary": {}}
    try:
        raw = state.load(absolute_file(contract_path))
        closed = guard_path(Path(contract_path).absolute().parent / "setup-replacement.json", raw).is_file()
        value = raw if closed else contract(contract_path)
    except (ValueError, OSError, KeyError, TypeError) as error:
        result["checks"]["contract"] = "failed"
        result["errors"] = {"contract": str(error)}
        return result
    result["run_id"] = value["run_id"]
    result["checks"]["contract"] = "passed"
    repos = value["repos"]
    failed = []
    for repo in repos:
        summary = digest(contract_path, repo, verbose)
        if verbose:
            result["repos"][repo] = summary
        else:
            result["repos"][repo] = {key: summary[key] for key in
                                     ("status", "current_status", "next_transitions",
                                      "remaining_findings", "artifacts", "checks", "review_budget", "gate_fix_budget",
                                      "setup_replacements")
                                     if key in summary}
            if "errors" in summary:
                result["repos"][repo]["errors"] = summary["errors"]
        if summary.get("status") != "ok":
            failed.append(repo)
    result["status"] = "ok" if not failed else "failed"
    result["checks"]["repos_ok"] = len(repos) - len(failed)
    result["checks"]["repos_failed"] = len(failed)
    result["checks"]["failed_repos"] = failed
    result["summary"] = {"total_repos": len(repos), "passed_repos": len(repos) - len(failed),
                         "failed_repos": len(failed)}
    return result
