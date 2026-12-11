"""Audit setup replacement history."""

from pathlib import Path
import hashlib
import json
import os
import re
import stat
import time

from typing import Any, NamedTuple


class ReplacementHistoryAccess(NamedTuple):
    TERMINAL: Any
    TRANSITIONS: Any
    VERSION: Any
    absolute_file: Any
    guard_path: Any
    guarded_bytes: Any
    guarded_load: Any
    guarded_resolve: Any
    guarded_sha: Any
    json_bytes: Any
    read_policy: Any
    require: Any
    setup_history: Any
    state: Any
    timestamp: Any
    with_read_policy: Any



def setup_history(contract_path, value, *, closed=False, require_telemetry=True, transaction_temp=None, access):
    """Inspect all run artifacts before permitting a setup-only replacement."""
    TERMINAL = access.TERMINAL
    TRANSITIONS = access.TRANSITIONS
    VERSION = access.VERSION
    guarded_resolve = access.guarded_resolve
    read_policy = access.read_policy
    require = access.require
    state = access.state
    timestamp = access.timestamp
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


def verify_closed_setup_history(inspect, previous, old, expected, *, transaction_temp=None, require):
    """Reinspect a complete snapshot when a publication temporary is disappearing."""
    temporary_name = re.compile(r"\.setup-replacement-[0-9a-f]{32}")
    for attempt in range(5):
        try:
            actual = inspect(previous, old, closed=True, transaction_temp=transaction_temp)
        except FileNotFoundError as error:
            if not error.filename or not temporary_name.fullmatch(Path(error.filename).name) or attempt == 4:
                raise
        except ValueError as error:
            if str(error) != "Setup directory changed during inspection" or attempt == 4:
                raise
        else:
            if actual == expected:
                return
            extra = set(actual) - set(expected)
            temporary_only = (bool(extra) and all(temporary_name.fullmatch(Path(path).name) for path in extra)
                              and {path: value for path, value in actual.items() if path not in extra} == expected)
            if not temporary_only or attempt == 4:
                require(False, "Replaced setup artifacts changed")
        time.sleep(.1)


def replacement_chain(value, contract_path, *, pending=None, access):
    """Verify the immutable links back through replaced setup runs."""
    VERSION = access.VERSION
    absolute_file = access.absolute_file
    guard_path = access.guard_path
    guarded_bytes = access.guarded_bytes
    guarded_load = access.guarded_load
    guarded_resolve = access.guarded_resolve
    guarded_sha = access.guarded_sha
    json_bytes = access.json_bytes
    read_policy = access.read_policy
    require = access.require
    setup_history = access.setup_history
    state = access.state
    with_read_policy = access.with_read_policy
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
        if pending_link:
            require(setup_history(previous, old, closed=True, transaction_temp=pending.get("temporary_path"))
                    == link["files"], "Replaced setup artifacts changed")
        else:
            verify_closed_setup_history(setup_history, previous, old, link["files"], require=require)
        records.append({"run_id": old["run_id"], "reason": link["reason"],
                        "contract_path": str(previous), "contract_sha256": link["contract_sha256"],
                        "closure_path": str(closure_path), "closure_sha256":
                        (pending["closure_sha256"] if pending_link
                         else guarded_sha(closure_path, old)), "files": link["files"]})
        current, current_path = old, previous
    return records
