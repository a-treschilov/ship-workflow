"""Journal a recoverable publication of a reviewed plan and its selected indexes."""

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import secrets
import stat
import ctypes
from contextlib import ExitStack
import errno
import sys
from types import SimpleNamespace


def load(name):
    spec = importlib.util.spec_from_file_location("ship_archive_transaction_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


indexes = load("archive_indexes")
selection = load("archive_index_selection")
index_swap = load("archive_index_swap")


def read_record(path, value, *, workflow):
    workflow.guard_path(path, value)
    data = workflow.state.capture_bytes(Path(path))
    return json.loads(data), hashlib.sha256(data).hexdigest()


def prepare(project, contract, value, preparation_path, inventory_path, selection_path, *,
            workflow, journal, verify_selection, eligible_path):
    """Record exactly the reviewed writes without changing any project document.

    The caller must independently replay the selection operation and the full
    completion proof in verify_selection. eligible_path must reject writes that
    would invalidate any current certificate source or check input.
    """
    project, contract = Path(project), Path(contract)
    preparation_path, inventory_path, selection_path = map(Path, (preparation_path, inventory_path, selection_path))
    root = contract.parent
    archive = root / "archive"
    workflow.require(project.is_absolute() and contract.is_absolute() and callable(verify_selection)
                     and callable(eligible_path) and all(path.parent == archive for path in
                         (preparation_path, inventory_path, selection_path)), "Invalid archive transaction inputs")
    verify_selection()
    prepared, prep_hash = read_record(preparation_path, value, workflow=workflow)
    inventory, inventory_hash = read_record(inventory_path, value, workflow=workflow)
    selected, selected_hash = read_record(selection_path, value, workflow=workflow)
    workflow.require(isinstance(prepared, dict) and isinstance(inventory, dict) and isinstance(selected, dict)
                     and prepared.get("run_id") == inventory.get("run_id") == selected.get("run_id") == value["run_id"]
                     and prepared.get("contract_path") == str(contract) and prepared.get("renderer") == "markdown-v1"
                     and inventory.get("preparation_path") == str(preparation_path)
                     and inventory.get("preparation_sha256") == prep_hash,
                     "Archive transaction inputs do not share the same preparation")
    result = selection.validate(selected.get("report"), inventory, inventory_hash)
    workflow.require(result == selected.get("result") and result["status"] == "ready",
                     "Archive index selection has unresolved decisions")
    seals = selected.get("artifact_hashes")
    workflow.require(isinstance(seals, dict) and seals.get(str(contract)) == indexes.pinned_sha(contract, state=workflow.state)
                     and seals.get(str(preparation_path)) == prep_hash and seals.get(str(inventory_path)) == inventory_hash
                     and seals.get(prepared.get("certificate_path")) == prepared.get("certificate_sha256"),
                     "Archive index selection does not seal its inputs")
    for path, digest in seals.items():
        workflow.guard_path(path, value)
        workflow.require(indexes.pinned_sha(path, state=workflow.state) == digest, "Archive selection evidence changed")
    source, destination = Path(prepared["source_path"]), Path(prepared["destination_path"])
    plans = project / "plans"
    workflow.require(source.is_absolute() and source.is_relative_to(plans) and not source.is_relative_to(plans / "done")
                     and destination == plans / "done" / source.relative_to(plans)
                     and str(source) == value["plan_path"] and prepared["source_sha256"] == value["plan_sha256"],
                     "Archive transaction paths differ from the approved plan")
    plan_preview = Path(prepared["preview_path"])
    workflow.require(plan_preview.parent == archive and indexes.pinned_sha(source, state=workflow.state) == value["plan_sha256"]
                     and indexes.pinned_sha(plan_preview, state=workflow.state) == prepared["preview_sha256"]
                     and not workflow.guarded_exists(destination, value), "Archive plan or destination changed")
    workflow.require(eligible_path(source) and eligible_path(destination),
                     "Archiving the plan would invalidate certified source or check inputs")
    roots = [project, *(Path(path) for path in value.get("repo_paths", {}).values())]
    rows = {item["path"]: item for item in inventory["documents"]}
    updates = []
    for name in result["update_paths"]:
        item = rows[name]
        path, baseline, preview = (Path(item[key]) for key in ("path", "baseline_path", "preview_path"))
        workflow.require(path.is_absolute() and ".." not in path.parts and any(path.is_relative_to(base) for base in roots)
                         and path not in {source, destination} and not path.is_relative_to(root)
                         and not any(part.casefold() in {".ship-runs", ".fix-runs", ".bootstrap-operations"} for part in path.parts)
                         and baseline.parent == archive / "index-baselines" and preview.parent == archive / "index-previews"
                         and eligible_path(path), "Archive index is outside the authorized, certification-safe scope")
        for candidate in (path, baseline, preview):
            workflow.guard_path(candidate, value)
        before, after = item["before_sha256"], item["preview_sha256"]
        workflow.require(indexes.pinned_sha(path, state=workflow.state) == before
                         and indexes.pinned_sha(baseline, state=workflow.state) == before
                         and indexes.pinned_sha(preview, state=workflow.state) == after
                         and seals.get(str(baseline)) == before and seals.get(str(preview)) == after,
                         "Archive index or its reviewed snapshots changed")
        info = workflow.state.capture_lstat(path)
        workflow.require(stat.S_ISREG(info.st_mode), "Archive index must be a regular file")
        updates.append({"path": name, "before_sha256": before, "after_sha256": after,
                        "baseline_path": str(baseline), "preview_path": str(preview), "mode": stat.S_IMODE(info.st_mode)})
    source_info = workflow.state.capture_lstat(source)
    workflow.require(stat.S_ISREG(source_info.st_mode), "Approved plan must be a regular file")
    intent = {"schema_version": 1, "run_id": value["run_id"], "contract_path": str(contract),
              "contract_sha256": indexes.pinned_sha(contract, state=workflow.state),
              "preparation_path": str(preparation_path), "preparation_sha256": prep_hash,
              "inventory_path": str(inventory_path), "inventory_sha256": inventory_hash,
              "selection_path": str(selection_path), "selection_sha256": selected_hash,
              "source_path": str(source), "source_sha256": value["plan_sha256"],
              "destination_path": str(destination), "preview_path": str(plan_preview),
              "preview_sha256": prepared["preview_sha256"], "source_mode": stat.S_IMODE(source_info.st_mode),
              "source_device": source_info.st_dev, "source_inode": source_info.st_ino,
              "source_size": source_info.st_size, "source_mtime_ns": source_info.st_mtime_ns,
              "source_ctime_ns": source_info.st_ctime_ns,
              "source_move_policy": "exclusive-rename-v1",
              "updates": updates}
    path = archive / ("transaction-" + workflow.state.digest(intent) + ".json")
    workflow.guard_path(path, value)
    verify_selection()
    for row in updates:
        workflow.require(indexes.pinned_sha(row["path"], state=workflow.state) == row["before_sha256"],
                         "Archive index changed during transaction preparation")
    try:
        journal.publish(path, intent, policy_contract=str(contract))
    except FileExistsError:
        existing, _ = journal.read(path)
        workflow.require(existing == intent, "Archive transaction content differs")
    return {"transaction_path": str(path), "transaction_sha256": indexes.pinned_sha(path, state=workflow.state),
            "destination_path": str(destination), "update_paths": result["update_paths"]}


def copy_checked(source, target, expected, *, workflow, deadline):
    digest = hashlib.sha256()
    with workflow.state.capture_open(Path(source)) as handle:
        before = os.fstat(handle.fileno())
        while True:
            indexes.check_deadline(deadline)
            chunk = handle.read(65536)
            if not chunk:
                break
            digest.update(chunk)
            target.write(chunk)
        after = os.fstat(handle.fileno())
    workflow.require((before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                     == (after.st_size, after.st_mtime_ns, after.st_ctime_ns)
                     and digest.hexdigest() == expected, "Archive preview changed while copying")


def stat_at(directory, name):
    try:
        return os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return None


def same_file_identity(first, second):
    return (second is not None and os.path.samestat(first, second)
            and (first.st_size, first.st_mtime_ns, first.st_ctime_ns, stat.S_IMODE(first.st_mode))
            == (second.st_size, second.st_mtime_ns, second.st_ctime_ns, stat.S_IMODE(second.st_mode)))


def atomic_rename_function():
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        function, exclusive = getattr(libc, "renameatx_np", None), 0x00000004
    elif sys.platform.startswith("linux"):
        function, exclusive = getattr(libc, "renameat2", None), 1
    else:
        function, exclusive = None, 0
    if function is None:
        raise OSError(errno.ENOTSUP, "Atomic archive rename and exchange are unavailable")
    function.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    function.restype = ctypes.c_int
    return function, exclusive


def exclusive_rename(source_directory, source, target_directory, target):
    """Atomically move an entry only if the target name does not exist."""
    if (not isinstance(source, str) or not isinstance(target, str) or source in {"", ".", ".."}
            or target in {"", ".", ".."} or Path(source).name != source or Path(target).name != target):
        raise ValueError("Exclusive archive rename requires entry names")
    function, flags = atomic_rename_function()
    if function(source_directory, os.fsencode(source), target_directory, os.fsencode(target), flags) != 0:
        number = ctypes.get_errno()
        raise OSError(number, os.strerror(number), target)


def exchange_entries(first_directory, first, second_directory, second):
    """Atomically exchange two entries without discarding either version."""
    if (not isinstance(first, str) or not isinstance(second, str) or first in {"", ".", ".."}
            or second in {"", ".", ".."} or Path(first).name != first or Path(second).name != second):
        raise ValueError("Archive exchange requires entry names")
    function, _ = atomic_rename_function()
    if function(first_directory, os.fsencode(first), second_directory, os.fsencode(second), 2) != 0:
        number = ctypes.get_errno()
        raise OSError(number, os.strerror(number), first)


def validate_intent(project, contract, value, intent, *, workflow):
    """Reconstruct all authorized writes from sealed preparation and selection."""
    project, contract = Path(project), Path(contract)
    root, archive = contract.parent, contract.parent / "archive"
    fields = {"schema_version", "run_id", "contract_path", "contract_sha256", "preparation_path", "preparation_sha256",
              "inventory_path", "inventory_sha256", "selection_path", "selection_sha256", "source_path", "source_sha256",
              "destination_path", "preview_path", "preview_sha256", "source_mode", "source_device", "source_inode",
              "source_size", "source_mtime_ns", "source_ctime_ns", "updates"}
    workflow.require(isinstance(intent, dict) and set(intent) in (fields, fields | {"source_move_policy"})
                     and ("source_move_policy" not in intent or intent["source_move_policy"] == "exclusive-rename-v1")
                     and type(intent.get("schema_version")) is int
                     and intent["schema_version"] == 1 and intent.get("run_id") == value["run_id"]
                     and intent.get("contract_path") == str(contract) and intent.get("source_path") == value["plan_path"]
                     and intent.get("source_sha256") == value["plan_sha256"] and isinstance(intent.get("updates"), list)
                     and type(intent.get("source_mode")) is int and 0 <= intent["source_mode"] <= 0o7777,
                     "Invalid archive transaction binding")
    workflow.require(all(type(intent[key]) is int and intent[key] >= 0 for key in
                         ("source_device", "source_inode", "source_size", "source_mtime_ns", "source_ctime_ns")),
                     "Invalid approved plan identity")
    for key in ("preparation_path", "inventory_path", "selection_path"):
        workflow.require(isinstance(intent[key], str) and Path(intent[key]).parent == archive,
                         "Archive transaction input must be run-local")
    prepared, prep_hash = read_record(intent["preparation_path"], value, workflow=workflow)
    inventory, inventory_hash = read_record(intent["inventory_path"], value, workflow=workflow)
    selected, selected_hash = read_record(intent["selection_path"], value, workflow=workflow)
    workflow.require(isinstance(prepared, dict) and isinstance(inventory, dict) and isinstance(selected, dict)
                     and prep_hash == intent["preparation_sha256"] and inventory_hash == intent["inventory_sha256"]
                     and selected_hash == intent["selection_sha256"]
                     and intent["contract_sha256"] == indexes.pinned_sha(contract, state=workflow.state)
                     and prepared.get("run_id") == inventory.get("run_id") == selected.get("run_id") == value["run_id"]
                     and prepared.get("contract_path") == str(contract) and prepared.get("renderer") == "markdown-v1"
                     and inventory.get("preparation_path") == intent["preparation_path"]
                     and inventory.get("preparation_sha256") == prep_hash,
                     "Archive transaction evidence changed")
    result = selection.validate(selected.get("report"), inventory, inventory_hash)
    workflow.require(result == selected.get("result") and result["status"] == "ready", "Archive selection is not complete")
    source, destination = Path(intent["source_path"]), Path(intent["destination_path"])
    plans = project / "plans"
    workflow.require(source.is_absolute() and ".." not in source.parts and source.is_relative_to(plans)
                     and not source.is_relative_to(plans / "done") and destination == plans / "done" / source.relative_to(plans)
                     and prepared.get("source_path") == str(source) and prepared.get("destination_path") == str(destination)
                     and prepared.get("source_sha256") == value["plan_sha256"]
                     and prepared.get("preview_path") == intent["preview_path"]
                     and prepared.get("preview_sha256") == intent["preview_sha256"]
                     and Path(intent["preview_path"]).parent == archive, "Archive transaction plan paths changed")
    roots = [project, *(Path(path) for path in value.get("repo_paths", {}).values())]
    candidates = {row["path"]: row for row in inventory["documents"]}
    workflow.require([row.get("path") for row in intent["updates"] if isinstance(row, dict)] == result["update_paths"]
                     and len(intent["updates"]) == len(result["update_paths"]), "Archive transaction updates differ from selection")
    for row in intent["updates"]:
        workflow.require(set(row) == {"path", "before_sha256", "after_sha256", "baseline_path", "preview_path", "mode"}
                         and type(row["mode"]) is int and 0 <= row["mode"] <= 0o7777, "Invalid archive index update")
        item = candidates[row["path"]]
        path, baseline, preview = (Path(row[key]) for key in ("path", "baseline_path", "preview_path"))
        workflow.require(path.is_absolute() and ".." not in path.parts and any(path.is_relative_to(base) for base in roots)
                         and path not in {source, destination} and not any(part.casefold() in {".ship-runs", ".fix-runs", ".bootstrap-operations"}
                                                                          for part in path.parts)
                         and baseline.parent == archive / "index-baselines" and preview.parent == archive / "index-previews"
                         and row["before_sha256"] == item["before_sha256"] and row["after_sha256"] == item["preview_sha256"]
                         and str(baseline) == item["baseline_path"] and str(preview) == item["preview_path"],
                         "Archive index update differs from its reviewed preview")
        for path_to_check, digest in ((baseline, row["before_sha256"]), (preview, row["after_sha256"])):
            workflow.guard_path(path_to_check, value)
            workflow.require(indexes.pinned_sha(path_to_check, state=workflow.state) == digest,
                             "Archive index snapshot changed")
    workflow.guard_path(intent["preview_path"], value)
    workflow.require(indexes.pinned_sha(intent["preview_path"], state=workflow.state) == intent["preview_sha256"],
                     "Archive plan preview changed")


def owned_temporaries(intent, intent_hash, value, *, workflow, journal):
    root = Path(intent["contract_path"]).parent
    archive = root / "archive"
    prefix = "temp-owner-" + intent_hash[:32] + "-"
    result = []
    for name in workflow.guarded_names(archive, value):
        if not name.startswith(prefix):
            continue
        nonce = name.removeprefix(prefix).removesuffix(".json")
        workflow.require(name == prefix + nonce + ".json" and len(nonce) == 32
                         and all(character in "0123456789abcdef" for character in nonce),
                         "Invalid archive temporary ownership record")
        owner_path = archive / name
        owner, owner_sha = read_record(owner_path, value, workflow=workflow)
        allowed = {str(path) for parent in (Path(intent["destination_path"]).parent, archive)
                   for path in temporary_paths(parent, "ship-archive-", nonce)}
        workflow.require(isinstance(owner, dict) and set(owner) == {"schema_version", "run_id", "transaction_sha256",
                          "temporary_path", "device", "inode"} and type(owner.get("schema_version")) is int
                         and owner["schema_version"] == 1
                         and owner.get("run_id") == value["run_id"] and owner.get("transaction_sha256") == intent_hash
                         and isinstance(owner.get("temporary_path"), str) and owner["temporary_path"] in allowed
                         and type(owner.get("device")) is int
                         and type(owner.get("inode")) is int, "Invalid archive temporary ownership record")
        result.append((Path(owner["temporary_path"]), owner_path, owner, owner_sha))
    return result


def temporary_paths(parent, prefix, nonce):
    return [parent / (leading + stem + nonce + suffix) for leading, stem, suffix in (
        (".", prefix, ".tmp"), ("", prefix, ".work"), (".", prefix, ""), ("", prefix, ""),
        (".", "a", ""), ("", "a", ""), ("", "_", ""), ("", "z", ".part"))]


def temporary_candidate(parent, prefix, eligible_path):
    for _ in range(16):
        nonce = secrets.token_hex(16)
        for path in temporary_paths(parent, prefix, nonce):
            try:
                if eligible_path(path):
                    return path, nonce
            except ValueError as error:
                if str(error) != "Path intersects read_excludes":
                    raise
    raise ValueError("No archive temporary path is outside certified inputs and read exclusions")


def publish_plan(intent, intent_hash, value, *, workflow, journal, eligible_path, deadline):
    """Publish the reviewed candidate with a retained transaction-owned link."""
    state = workflow.state
    destination = Path(intent["destination_path"])
    workflow.guard_path(destination, value)
    root = Path(intent["contract_path"]).parent
    with ExitStack() as stack:
        directory = stack.enter_context(state.open_directory(destination.parent, create=True))
        archive_directory = stack.enter_context(state.open_directory(root / "archive"))
        target = stat_at(directory, destination.name)
        selected = None
        created_here = False
        for temporary, owner_path, owner, owner_sha in owned_temporaries(intent, intent_hash, value, workflow=workflow, journal=journal):
            try:
                workflow.guard_path(temporary, value)
                if not eligible_path(temporary):
                    continue
            except ValueError as error:
                if str(error) == "Path intersects read_excludes":
                    continue
                raise
            temporary_directory = archive_directory if temporary.parent == root / "archive" else directory
            candidate = stat_at(temporary_directory, temporary.name)
            if (candidate is None and target is not None and stat.S_ISREG(target.st_mode)
                    and (target.st_dev, target.st_ino) == (owner["device"], owner["inode"])):
                os.link(destination.name, temporary.name, src_dir_fd=directory, dst_dir_fd=temporary_directory, follow_symlinks=False)
                os.fsync(temporary_directory)
                candidate = stat_at(temporary_directory, temporary.name)
            if (candidate is None or not stat.S_ISREG(candidate.st_mode) or candidate.st_uid != os.getuid()
                    or (candidate.st_dev, candidate.st_ino) != (owner["device"], owner["inode"])):
                continue
            if target is not None and not os.path.samestat(target, candidate):
                continue
            if target is None and (candidate.st_nlink != 1 or stat.S_IMODE(candidate.st_mode) != intent["source_mode"]
                    or indexes.pinned_sha(temporary, state=state, deadline=deadline) != intent["preview_sha256"]):
                continue
            selected = (temporary, owner_path, owner, owner_sha, candidate)
            break
        if selected is None:
            workflow.require(target is None, "Archive destination already exists")
            temp_parent = destination.parent
            candidate_path = None
            if os.fstat(archive_directory).st_dev == os.fstat(directory).st_dev:
                try:
                    candidate_path = temporary_candidate(root / "archive", "ship-archive-", eligible_path)
                    temp_parent = root / "archive"
                except ValueError as error:
                    if str(error) != "No archive temporary path is outside certified inputs and read exclusions":
                        raise
            temporary_directory = archive_directory if temp_parent == root / "archive" else directory
            for attempt in range(16):
                temporary, nonce = candidate_path or temporary_candidate(temp_parent, "ship-archive-", eligible_path)
                candidate_path = None
                workflow.guard_path(temporary, value)
                try:
                    fd = os.open(temporary.name, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=temporary_directory)
                    break
                except FileExistsError:
                    if attempt == 15:
                        raise
            candidate = os.fstat(fd)
            owner_path = root / "archive" / ("temp-owner-" + intent_hash[:32] + "-" + nonce + ".json")
            workflow.guard_path(owner_path, value)
            owner = {"schema_version": 1, "run_id": value["run_id"], "transaction_sha256": intent_hash,
                     "temporary_path": str(temporary), "device": candidate.st_dev, "inode": candidate.st_ino}
            try:
                journal.publish(owner_path, owner, policy_contract=intent["contract_path"])
            except BaseException:
                os.close(fd)
                raise
            os.close(fd)
            owner_sha = indexes.pinned_sha(owner_path, state=state, deadline=deadline)
            selected = (temporary, owner_path, owner, owner_sha, candidate)
            created_here = True
        temporary, owner_path, owner, owner_sha, candidate = selected
        workflow.guard_path(temporary, value)
        if target is None:
            workflow.require(candidate.st_nlink == 1 and eligible_path(temporary), "Archive temporary file is not safe to reuse")
            if created_here:
                fd = os.open(temporary.name, os.O_RDWR | os.O_NOFOLLOW, dir_fd=temporary_directory)
                with os.fdopen(fd, "r+b", closefd=True) as handle:
                    workflow.require(os.path.samestat(candidate, os.fstat(handle.fileno())), "Archive temporary file changed")
                    os.ftruncate(handle.fileno(), 0)
                    copy_checked(intent["preview_path"], handle, intent["preview_sha256"], workflow=workflow, deadline=deadline)
                    os.fchmod(handle.fileno(), intent["source_mode"])
                    handle.flush()
                    os.fsync(handle.fileno())
                candidate = os.stat(temporary.name, dir_fd=temporary_directory, follow_symlinks=False)
        if target is None:
            os.link(temporary.name, destination.name, src_dir_fd=temporary_directory, dst_dir_fd=directory, follow_symlinks=False)
            os.fsync(directory)
            target = os.stat(destination.name, dir_fd=directory, follow_symlinks=False)
        workflow.require(stat.S_ISREG(target.st_mode) and os.path.samestat(target, candidate)
                         and stat.S_IMODE(target.st_mode) == intent["source_mode"]
                         and indexes.pinned_sha(destination, state=state, deadline=deadline) == intent["preview_sha256"],
                         "Archive destination does not belong to this transaction")
    return str(temporary), str(owner_path), owner_sha


def index_access():
    return SimpleNamespace(stat_at=stat_at, temporary_candidate=temporary_candidate, temporary_paths=temporary_paths,
                           copy_checked=copy_checked, exchange_entries=exchange_entries, exclusive_rename=exclusive_rename,
                           pinned_sha=indexes.pinned_sha)


def replace_index(row, value, *, contract, transaction_sha, journal, workflow, eligible_path, deadline):
    return index_swap.apply(row, contract, value, transaction_sha, workflow=workflow, journal=journal,
                            eligible_path=eligible_path, deadline=deadline, access=index_access())


def apply_prepared(project, contract, value, transaction_path, *, workflow, journal, verify_proofs, eligible_path):
    """Publish the prepared destination and index updates, but retain the live plan.

    Source removal is deliberately separate: callers must first install the
    archive-aware history verifier and only then finalize a ready transaction.
    """
    atomic_rename_function()
    project, contract, transaction_path = map(Path, (project, contract, transaction_path))
    root = contract.parent
    workflow.require(transaction_path.parent == root / "archive" and transaction_path.name.startswith("transaction-")
                     and transaction_path.suffix == ".json" and callable(verify_proofs)
                     and callable(eligible_path), "Invalid archive transaction")
    intent, intent_hash = read_record(transaction_path, value, workflow=workflow)
    workflow.require(transaction_path.name == "transaction-" + workflow.state.digest(intent) + ".json",
                     "Archive transaction name does not bind its content")
    validate_intent(project, contract, value, intent, workflow=workflow)
    deadline = journal.autonomous_deadline(str(contract))
    roots = [str(project), *value.get("repo_paths", {}).values()]
    for candidate in (project, Path("/tmp"), *(Path(path) for path in roots)):
        workflow.guard_path(candidate, value)
    locks = journal.repository_locks.paths(roots, write=True)
    for lock in locks:
        workflow.guard_path(lock["path"], value)
    descriptors = journal.acquire_repository_locks(locks, deadline=deadline.isoformat() if deadline is not None else None)
    try:
        validate_intent(project, contract, value, intent, workflow=workflow)
        verify_proofs(intent)
        source_info = workflow.state.capture_lstat(Path(intent["source_path"]))
        workflow.require(indexes.pinned_sha(transaction_path, state=workflow.state, deadline=deadline) == intent_hash
                         and indexes.pinned_sha(intent["source_path"], state=workflow.state, deadline=deadline) == intent["source_sha256"]
                         and same_source_identity(source_info, intent)
                         and eligible_path(Path(intent["source_path"])) and eligible_path(Path(intent["destination_path"])),
                         "Archive transaction source changed")
        active_path = root / "archive/active-transaction.json"
        workflow.guard_path(active_path, value)
        active = {"schema_version": 1, "run_id": value["run_id"], "transaction_path": str(transaction_path),
                  "transaction_sha256": intent_hash}
        if not workflow.guarded_exists(active_path, value):
            for row in intent["updates"]:
                info = workflow.state.capture_lstat(Path(row["path"]))
                workflow.require(stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == row["mode"]
                                 and indexes.pinned_sha(row["path"], state=workflow.state, deadline=deadline) == row["before_sha256"],
                                 "Archive index changed before transaction start")
        try:
            journal.publish(active_path, active, policy_contract=str(contract))
        except FileExistsError:
            existing, _ = journal.read(active_path)
            workflow.require(existing == active, "A different archive transaction is already active")
        temporary, owner_path, owner_sha = publish_plan(intent, intent_hash, value, workflow=workflow,
                                                         journal=journal, eligible_path=eligible_path, deadline=deadline)
        completed_updates = []
        for row in intent["updates"]:
            verify_proofs(intent)
            workflow.require(eligible_path(Path(row["path"])), "Archive index would invalidate certified source")
            done = replace_index(row, value, contract=contract, transaction_sha=intent_hash, journal=journal,
                                 workflow=workflow, eligible_path=eligible_path, deadline=deadline)
            completed_updates.append({"path": row["path"], "sha256": row["after_sha256"], "done_path": done,
                                      "done_sha256": indexes.pinned_sha(done, state=workflow.state, deadline=deadline)})
        verify_proofs(intent)
        workflow.require(indexes.pinned_sha(intent["source_path"], state=workflow.state, deadline=deadline) == intent["source_sha256"]
                         and indexes.pinned_sha(intent["destination_path"], state=workflow.state, deadline=deadline) == intent["preview_sha256"]
                         and all(indexes.pinned_sha(row["path"], state=workflow.state, deadline=deadline) == row["after_sha256"]
                                 for row in intent["updates"]), "Archive publication changed before readiness")
        ready = {"schema_version": 1, "run_id": value["run_id"], "transaction_path": str(transaction_path),
                 "transaction_sha256": intent_hash, "destination_path": intent["destination_path"],
                 "destination_sha256": intent["preview_sha256"], "temporary_path": temporary,
                 "temporary_owner_path": owner_path, "temporary_owner_sha256": owner_sha,
                 "index_policy": "swap-v1", "updates": completed_updates}
        ready_path = root / "archive/publication-ready.json"
        workflow.guard_path(ready_path, value)
        try:
            journal.publish(ready_path, ready, policy_contract=str(contract))
        except FileExistsError:
            existing, _ = journal.read(ready_path)
            workflow.require(existing == ready, "Archive publication readiness differs")
        return {"ready_path": str(ready_path), "destination_path": intent["destination_path"],
                "updated_indexes": [row["path"] for row in intent["updates"]]}
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def verify_ready(project, contract, value, *, workflow, journal, verify_proofs):
    """Verify a ready or finalized transaction without relying on mutable indexes."""
    project, contract = Path(project), Path(contract)
    root = contract.parent
    ready_path = root / "archive/publication-ready.json"
    ready, ready_hash = read_record(ready_path, value, workflow=workflow)
    active_path = root / "archive/active-transaction.json"
    active, _ = read_record(active_path, value, workflow=workflow)
    workflow.require(isinstance(active, dict) and set(active) == {"schema_version", "run_id", "transaction_path", "transaction_sha256"}
                     and type(active.get("schema_version")) is int and active["schema_version"] == 1
                     and active.get("run_id") == value["run_id"]
                     and isinstance(active.get("transaction_path"), str), "Invalid active archive transaction")
    transaction_path = Path(active["transaction_path"])
    workflow.require(transaction_path.parent == root / "archive", "Archive transaction must be run-local")
    intent, intent_hash = read_record(transaction_path, value, workflow=workflow)
    workflow.require(active.get("transaction_sha256") == intent_hash
                     and transaction_path.name == "transaction-" + workflow.state.digest(intent) + ".json",
                     "Active archive transaction changed")
    validate_intent(project, contract, value, intent, workflow=workflow)
    verify_proofs(intent)
    destination = Path(intent["destination_path"])
    workflow.require(isinstance(ready, dict) and isinstance(ready.get("temporary_path"), str),
                     "Invalid archive readiness temporary binding")
    legacy = "temporary_owner_path" not in ready and "temporary_owner_sha256" not in ready
    owner = None
    if legacy:
        temporary = destination.parent / (".ship-archive-" + intent_hash[:32] + ".tmp")
    else:
        workflow.require(isinstance(ready.get("temporary_owner_path"), str), "Invalid archive readiness temporary binding")
        owners = [(path, owner_path, owner, digest) for path, owner_path, owner, digest in
                  owned_temporaries(intent, intent_hash, value, workflow=workflow, journal=journal)
                  if str(path) == ready["temporary_path"] and str(owner_path) == ready["temporary_owner_path"]
                  and digest == ready.get("temporary_owner_sha256")]
        workflow.require(len(owners) == 1, "Archive temporary ownership is not bound to readiness")
        temporary, owner_path, owner, owner_sha = owners[0]
    final_path = root / "archive/publication.json"
    final_exists = workflow.guarded_exists(final_path, value)
    update_records = []
    if "index_policy" in ready:
        workflow.require(ready["index_policy"] == "swap-v1", "Unsupported archive index publication policy")
        for row in intent["updates"]:
            _, done_path = index_swap.marker_names(root, intent_hash, row["path"])
            done, done_sha = read_record(done_path, value, workflow=workflow)
            index_swap.validate_done(done, contract, value, intent_hash, row, workflow=workflow, journal=journal,
                                     access=index_access(), require_current=not final_exists)
            update_records.append({"path": row["path"], "sha256": row["after_sha256"],
                                   "done_path": str(done_path), "done_sha256": done_sha})
    else:
        update_records = [{"path": row["path"], "sha256": row["after_sha256"]} for row in intent["updates"]]
    expected = {"schema_version": 1, "run_id": value["run_id"], "transaction_path": str(transaction_path),
                "transaction_sha256": intent_hash, "destination_path": str(destination),
                "destination_sha256": intent["preview_sha256"], "temporary_path": str(temporary),
                **({} if legacy else {"temporary_owner_path": str(owner_path), "temporary_owner_sha256": owner_sha}),
                **({"index_policy": "swap-v1"} if "index_policy" in ready else {}), "updates": update_records}
    workflow.require(type(ready.get("schema_version")) is int and ready == expected,
                     "Archive publication readiness differs from the transaction")
    workflow.guard_path(destination, value)
    workflow.guard_path(temporary, value)
    workflow.require(indexes.pinned_sha(destination, state=workflow.state) == intent["preview_sha256"],
                     "Published archive changed")
    if not final_exists:
        for row in ready["updates"]:
            workflow.guard_path(row["path"], value)
            workflow.require(indexes.pinned_sha(row["path"], state=workflow.state) == row["sha256"],
                             "Archived plan index changed before publication was sealed")
    source = Path(intent["source_path"])
    workflow.guard_path(source, value)
    try:
        with workflow.state.open_directory(source.parent) as source_dir:
            source_present = stat_at(source_dir, source.name) is not None
    except FileNotFoundError:
        source_present = False
    moved = existing_moved_source(intent, intent_hash, value, workflow=workflow, journal=journal)
    if not source_present and intent.get("source_move_policy") == "exclusive-rename-v1":
        workflow.require(moved is not None, "Archived plan source backup is missing")
    if final_exists:
        final, _ = read_record(final_path, value, workflow=workflow)
        expected_final = {"schema_version": 1, "run_id": value["run_id"], "ready_path": str(ready_path),
                          "ready_sha256": ready_hash, "transaction_path": str(transaction_path),
                          "transaction_sha256": intent_hash, "source_path": intent["source_path"],
                          "source_sha256": intent["source_sha256"], "destination_path": str(destination),
                          "destination_sha256": intent["preview_sha256"]}
        if "source_move_path" in final or "source_move_sha256" in final:
            workflow.require(moved is not None, "Archived plan source backup is missing")
            expected_final.update(source_move_path=str(moved[0]), source_move_sha256=moved[1])
        elif intent.get("source_move_policy") == "exclusive-rename-v1":
            raise ValueError("Archive final record lacks its source move evidence")
        workflow.require(isinstance(final, dict) and type(final.get("schema_version")) is int and final == expected_final,
                         "Archive final record differs from readiness")
    else:
        with workflow.state.open_directory(destination.parent) as directory, workflow.state.open_directory(temporary.parent) as temporary_directory:
            target, candidate = stat_at(directory, destination.name), stat_at(temporary_directory, temporary.name)
            workflow.require(target is not None and candidate is not None and stat.S_ISREG(target.st_mode)
                             and stat.S_ISREG(candidate.st_mode) and os.path.samestat(target, candidate)
                             and (legacy or (candidate.st_dev, candidate.st_ino) == (owner["device"], owner["inode"])),
                             "Archive destination does not belong to the ready transaction")
    return intent, intent_hash, ready, ready_hash


def same_source_identity(info, intent):
    return (stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == intent["source_mode"]
            and (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
            == tuple(intent[key] for key in ("source_device", "source_inode", "source_size", "source_mtime_ns", "source_ctime_ns")))


def same_moved_source(info, intent):
    return (stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == intent["source_mode"]
            and (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
            == tuple(intent[key] for key in ("source_device", "source_inode", "source_size", "source_mtime_ns")))


def source_moves(intent, intent_hash, value, *, workflow, journal):
    root = Path(intent["contract_path"]).parent
    archive = root / "archive"
    source = Path(intent["source_path"])
    prefix = "source-move-" + intent_hash[:32] + "-"
    result = []
    for name in workflow.guarded_names(archive, value):
        if not name.startswith(prefix):
            continue
        nonce = name.removeprefix(prefix).removesuffix(".json")
        workflow.require(name == prefix + nonce + ".json" and len(nonce) == 32
                         and all(character in "0123456789abcdef" for character in nonce),
                         "Invalid source move record")
        marker_path = archive / name
        marker, digest = read_record(marker_path, value, workflow=workflow)
        allowed = {str(archive / ("original-plan-" + nonce + ".md")),
                   *(str(path) for path in temporary_paths(source.parent, "ship-plan-", nonce))}
        workflow.require(isinstance(marker, dict) and set(marker) == {"schema_version", "run_id", "transaction_sha256",
                          "source_path", "source_sha256", "backup_path"} and type(marker.get("schema_version")) is int
                         and marker["schema_version"] == 1 and marker.get("run_id") == value["run_id"]
                         and marker.get("transaction_sha256") == intent_hash and marker.get("source_path") == str(source)
                         and marker.get("source_sha256") == intent["source_sha256"]
                         and isinstance(marker.get("backup_path"), str) and marker["backup_path"] in allowed,
                         "Invalid source move record")
        result.append((marker_path, digest, Path(marker["backup_path"])))
    return result


def existing_moved_source(intent, intent_hash, value, *, workflow, journal):
    matches = []
    for marker, digest, backup in source_moves(intent, intent_hash, value, workflow=workflow, journal=journal):
        workflow.guard_path(backup, value)
        try:
            info = workflow.state.capture_lstat(backup)
        except FileNotFoundError:
            continue
        if (same_moved_source(info, intent)
                and indexes.pinned_sha(backup, state=workflow.state) == intent["source_sha256"]):
            matches.append((marker, digest, backup))
    workflow.require(len(matches) <= 1, "Multiple original plan backups require reconciliation")
    return matches[0] if matches else None


def move_source(intent, intent_hash, value, *, workflow, journal, eligible_path, deadline):
    """Move the original to an exclusive backup without unlinking an unchecked replacement."""
    state = workflow.state
    source = Path(intent["source_path"])
    archive = Path(intent["contract_path"]).parent / "archive"
    workflow.guard_path(source, value)
    with state.open_directory(source.parent) as source_dir, state.open_directory(archive) as archive_dir:
        source_fd = os.open(source.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=source_dir)
        try:
            initial = os.fstat(source_fd)
            workflow.require(same_source_identity(initial, intent)
                             and indexes.pinned_sha(source, state=state, deadline=deadline) == intent["source_sha256"],
                             "Approved plan changed before archival")
            same_device = os.fstat(source_dir).st_dev == os.fstat(archive_dir).st_dev
            previous = source_moves(intent, intent_hash, value, workflow=workflow, journal=journal)
            for attempt in range(32):
                check = previous.pop(0) if previous else None
                if check is None:
                    nonce = secrets.token_hex(16)
                    preferred = archive / ("original-plan-" + nonce + ".md")
                    if same_device and eligible_path(preferred):
                        backup = preferred
                    else:
                        backup, nonce = temporary_candidate(source.parent, "ship-plan-", eligible_path)
                    workflow.guard_path(backup, value)
                    marker = archive / ("source-move-" + intent_hash[:32] + "-" + nonce + ".json")
                    workflow.guard_path(marker, value)
                    record = {"schema_version": 1, "run_id": value["run_id"], "transaction_sha256": intent_hash,
                              "source_path": str(source), "source_sha256": intent["source_sha256"], "backup_path": str(backup)}
                    try:
                        journal.publish(marker, record, policy_contract=intent["contract_path"])
                    except FileExistsError:
                        continue
                    marker_sha = indexes.pinned_sha(marker, state=state, deadline=deadline)
                else:
                    marker, marker_sha, backup = check
                    workflow.guard_path(backup, value)
                    if not eligible_path(backup):
                        continue
                with state.open_directory(backup.parent) as target_dir:
                    if stat_at(target_dir, backup.name) is not None:
                        continue
                    observed = stat_at(source_dir, source.name)
                    workflow.require(observed is not None and same_source_identity(observed, intent)
                                     and os.path.samestat(initial, observed), "Approved plan changed before archival")
                    try:
                        exclusive_rename(source_dir, source.name, target_dir, backup.name)
                    except FileExistsError:
                        continue
                    except OSError as error:
                        if error.errno == errno.EXDEV and backup.parent == archive:
                            same_device = False
                            continue
                        raise
                    os.fsync(source_dir)
                    if source_dir != target_dir:
                        os.fsync(target_dir)
                    try:
                        moved = stat_at(target_dir, backup.name)
                        valid = (moved is not None and os.path.samestat(initial, moved) and same_moved_source(moved, intent)
                                 and indexes.pinned_sha(backup, state=state, deadline=deadline) == intent["source_sha256"])
                    except (ValueError, OSError) as error:
                        try:
                            exclusive_rename(target_dir, backup.name, source_dir, source.name)
                            os.fsync(source_dir)
                        except OSError:
                            pass
                        raise ValueError("Cannot verify the moved plan; inspect " + str(source) + " and " + str(backup)) from error
                    if not valid:
                        try:
                            exclusive_rename(target_dir, backup.name, source_dir, source.name)
                            os.fsync(source_dir)
                        except OSError:
                            pass
                        raise ValueError("Approved plan changed during archival; inspect " + str(source) + " and " + str(backup))
                    return marker, marker_sha, backup
            raise ValueError("Cannot allocate an exclusive archive source backup")
        finally:
            os.close(source_fd)


def finalize(project, contract, value, *, workflow, journal, verify_proofs, eligible_path):
    """Remove the verified live plan and publish a recoverable final record.

    Only call after the installed contract validator understands the ready
    transaction when the original plan no longer exists.
    """
    project, contract = Path(project), Path(contract)
    deadline = journal.autonomous_deadline(str(contract))
    roots = [str(project), *value.get("repo_paths", {}).values()]
    for candidate in (project, Path("/tmp"), *(Path(path) for path in roots)):
        workflow.guard_path(candidate, value)
    locks = journal.repository_locks.paths(roots, write=True)
    for lock in locks:
        workflow.guard_path(lock["path"], value)
    descriptors = journal.acquire_repository_locks(locks, deadline=deadline.isoformat() if deadline is not None else None)
    try:
        intent, intent_hash, ready, ready_hash = verify_ready(project, contract, value, workflow=workflow,
                                                               journal=journal, verify_proofs=verify_proofs)
        source = Path(intent["source_path"])
        workflow.guard_path(source, value)
        workflow.require(eligible_path(source) and eligible_path(Path(intent["destination_path"])),
                         "Archiving the plan would invalidate certified source")
        final_path = contract.parent / "archive/publication.json"
        finalized = workflow.guarded_exists(final_path, value)
        try:
            with workflow.state.open_directory(source.parent) as directory:
                current = stat_at(directory, source.name)
        except FileNotFoundError:
            current = None
        workflow.require(not finalized or current is None, "A plan appeared at the original path after archival")
        moved = existing_moved_source(intent, intent_hash, value, workflow=workflow, journal=journal)
        if current is not None:
            workflow.require(moved is None and same_source_identity(current, intent)
                             and indexes.pinned_sha(source, state=workflow.state, deadline=deadline) == intent["source_sha256"]
                             and all(indexes.pinned_sha(row["path"], state=workflow.state, deadline=deadline) == row["after_sha256"]
                                     for row in intent["updates"]), "Archive inputs changed before plan removal")
            moved = move_source(intent, intent_hash, value, workflow=workflow, journal=journal,
                                eligible_path=eligible_path, deadline=deadline)
        if intent.get("source_move_policy") == "exclusive-rename-v1":
            workflow.require(moved is not None, "Archived plan source backup is missing")
        verify_proofs(intent)
        final = {"schema_version": 1, "run_id": value["run_id"], "ready_path": str(contract.parent / "archive/publication-ready.json"),
                 "ready_sha256": ready_hash, "transaction_path": ready["transaction_path"],
                 "transaction_sha256": intent_hash, "source_path": intent["source_path"],
                 "source_sha256": intent["source_sha256"], "destination_path": intent["destination_path"],
                 "destination_sha256": intent["preview_sha256"]}
        if moved is not None:
            final.update(source_move_path=str(moved[0]), source_move_sha256=moved[1])
        workflow.guard_path(final_path, value)
        try:
            journal.publish(final_path, final, policy_contract=str(contract))
        except FileExistsError:
            existing, _ = journal.read(final_path)
            workflow.require(existing == final, "Archive final record differs")
        verify_ready(project, contract, value, workflow=workflow, journal=journal, verify_proofs=verify_proofs)
        # Retain the ownership witness: unlinking a path after checking its inode
        # can remove a concurrent replacement. Run-local witnesses are preferred;
        # cross-device publication retains the witness beside the destination.
        try:
            with workflow.state.open_directory(source.parent) as directory:
                workflow.require(stat_at(directory, source.name) is None, "A plan appeared at the original path after archival")
        except FileNotFoundError:
            pass
        return {"status": "completed", "archive_status": "archived", "archive_path": intent["destination_path"],
                "publication_path": str(final_path)}
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)
