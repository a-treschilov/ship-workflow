#!/usr/bin/env python3
"""Capture source state and validate immutable workflow artifacts without running gates."""

import errno
import fcntl
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata


import importlib.util
import _imp

_binding_path = Path(__file__).resolve().parent.parent / "lib" / "controller_binding.py"
_binding_key = "ship_controller_binding:" + str(_binding_path)
_imp.acquire_lock()
try:
    controller_binding = sys.modules.get(_binding_key)
    if controller_binding is None:
        _binding_spec = importlib.util.spec_from_file_location(_binding_key, _binding_path)
        controller_binding = importlib.util.module_from_spec(_binding_spec)
        _binding_spec.loader.exec_module(controller_binding)
        sys.modules[_binding_key] = controller_binding
finally:
    _imp.release_lock()

_git_spec = importlib.util.spec_from_file_location("ship_git_index", Path(__file__).resolve().parent.parent / "lib" / "git_index.py")
git_index = importlib.util.module_from_spec(_git_spec)
_git_spec.loader.exec_module(git_index)
_validation_spec = importlib.util.spec_from_file_location("ship_artifact_validation", Path(__file__).resolve().parent.parent / "lib" / "artifact_validation.py")
artifact_validation = importlib.util.module_from_spec(_validation_spec)
_validation_spec.loader.exec_module(artifact_validation)
_operations_spec = importlib.util.spec_from_file_location("ship_state_operations", Path(__file__).resolve().parent.parent / "lib" / "state_operations.py")
state_operations = importlib.util.module_from_spec(_operations_spec)
_operations_spec.loader.exec_module(state_operations)
_baseline_spec = importlib.util.spec_from_file_location("ship_baseline", Path(__file__).resolve().parent.parent / "lib" / "baseline.py")
baseline_module = importlib.util.module_from_spec(_baseline_spec)
_baseline_spec.loader.exec_module(baseline_module)
_touched_spec = importlib.util.spec_from_file_location("ship_touched_scope", Path(__file__).resolve().parent.parent / "lib" / "touched_scope.py")
touched_scope = importlib.util.module_from_spec(_touched_spec)
_touched_spec.loader.exec_module(touched_scope)
_capture_spec = importlib.util.spec_from_file_location("ship_git_capture", Path(__file__).resolve().parent.parent / "lib" / "git_capture.py")
git_capture_module = importlib.util.module_from_spec(_capture_spec)
_capture_spec.loader.exec_module(git_capture_module)
_paths_spec = importlib.util.spec_from_file_location("ship_descriptor_paths", Path(__file__).resolve().parent.parent / "lib" / "descriptor_paths.py")
descriptor_paths = importlib.util.module_from_spec(_paths_spec)
_paths_spec.loader.exec_module(descriptor_paths)
nul_paths = git_index.nul_paths
isolated_git_env = git_index.isolated_git_env
exclude_index_entry = git_index.exclude_index_entry
git_wildmatch = git_index.git_wildmatch


def isolated_index_exclusions(data, oid_length, names, pathspecs):
    return git_index.isolated_index_exclusions(data, oid_length, names, pathspecs, require=require)


def git_config_path(value, parent):
    return git_index.git_config_path(value, parent, require=require)


def unquote_git_path(path):
    return git_index.unquote_git_path(path, require=require)


def tree_entries(data, oid_length):
    return git_index.tree_entries(data, oid_length, require=require)


DEFAULT_EXCLUDES = (".claude/review-findings.json", ".claude/review-applied.json")
MISSING = {"kind": "missing"}
SEVERITIES = {"Critical", "Warning", "Suggestion"}
END_REASONS = {"done", "context", "api-error", "user-stop", "timeout", "unknown"}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def timestamp(value):
    text(value, "timestamp")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    require(parsed.tzinfo is not None, "Timestamp needs timezone")
    return parsed


def load(path):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=True).encode()).hexdigest()


_helper_access_binding = None


def configure_helper_binding(binding):
    """Install the enclosing controller's immutable policy for one helper process."""
    global _helper_access_binding
    require(isinstance(binding, dict) and set(binding) == {"contract_path", "contract_sha256", "inherited_policy"}
            and isinstance(binding["contract_path"], str) and Path(binding["contract_path"]).is_absolute()
            and isinstance(binding["contract_sha256"], str)
            and re.fullmatch(r"[0-9a-f]{64}", binding["contract_sha256"])
            and isinstance(binding["inherited_policy"], (list, tuple)), "Invalid helper access binding")
    policies = []
    for item in binding["inherited_policy"]:
        require(isinstance(item, (list, tuple)) and len(item) == 2 and isinstance(item[0], str)
                and Path(item[0]).is_absolute() and isinstance(item[1], (list, tuple)), "Invalid helper access policy")
        for path in item[1]:
            relative_path(path)
        policies.append((item[0], tuple(item[1])))
    normalized = {**binding, "inherited_policy": tuple(policies)}
    require(_helper_access_binding is None or _helper_access_binding == normalized,
            "Helper access binding cannot change")
    _helper_access_binding = normalized


def contract_read_policy(path):
    """Read the declared exclusions or refuse a policy that cannot be enforced."""
    binding = _helper_access_binding or controller_binding.current()
    if binding is not None:
        inherited = binding["inherited_policy"]
        selected = Path(path).absolute() == Path(binding["contract_path"])
        guarded = guard_excluded_paths(Path(path).absolute(), inherited, pinned=bool(inherited))
        if not inherited:
            guarded = guarded.resolve()
        try:
            with capture_open(guarded) as handle:
                content = handle.read()
            if selected and binding["contract_sha256"] is not None:
                require(hashlib.sha256(content).hexdigest() == binding["contract_sha256"],
                        "Helper contract changed")
            value = json.loads(content)
        except (json.JSONDecodeError, FileNotFoundError):
            if selected:
                raise
            return inherited
        return (*inherited, *read_policy_input(value)) if isinstance(value, dict) else inherited
    try:
        contract = load(path)
    except (json.JSONDecodeError, FileNotFoundError):
        return ()
    if not isinstance(contract, dict):
        return ()
    return read_policy_input(contract)


def read_policy_input(contract):
    """Validate an explicit exclusion policy and return the guarded roots."""
    if not isinstance(contract, dict):
        raise ValueError("Invalid read policy")
    exclusions = contract.get("read_excludes", {})
    require(isinstance(exclusions, dict), "Invalid read_excludes")
    roots = contract.get("repo_paths", {})
    require(isinstance(roots, dict), "Invalid repository paths")
    policies = []
    for repo, paths in exclusions.items():
        require(isinstance(paths, list) and all(isinstance(path, str) for path in paths), "Invalid read_excludes")
        root = roots.get(repo)
        require(isinstance(root, str) and Path(root).is_absolute(), "Invalid read_excludes repository")
        for excluded in paths:
            relative_path(excluded)
        if paths:
            policies.append((root, tuple(paths)))
    inherited = contract.get("inherited_read_policy")
    if inherited is not None:
        require(isinstance(inherited, dict) and set(inherited) == {"repo_paths", "read_excludes"},
                "Invalid inherited read policy")
        policies.extend(read_policy_input(inherited))
    merged = {}
    for root, paths in policies:
        merged.setdefault(root, set()).update(paths)
    return tuple(sorted((root, tuple(sorted(paths))) for root, paths in merged.items()))


def publish_once(path, writer, *, pinned=False, temporary_path=None, sync=False, mode=0o666, before_link=None):
    binding = _helper_access_binding or controller_binding.current()
    if binding is not None:
        contract_read_policy(binding["contract_path"])
    path = Path(path)
    if not pinned:
        path.parent.mkdir(parents=True, exist_ok=True)
        path = path.parent.resolve() / path.name
    temporary = Path(temporary_path) if temporary_path else path.parent / (".ship-write-" + secrets.token_hex(16) + ".tmp")
    require(temporary.parent == path.parent, "Temporary file must share the destination directory")
    with open_directory(path.parent, create=True) as parent:
        created = False
        try:
            fd = os.open(temporary.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode, dir_fd=parent)
            created = True
            with os.fdopen(fd, "wb") as handle:
                writer(handle)
                if sync:
                    handle.flush()
                    os.fsync(handle.fileno())
            if binding is not None:
                contract_read_policy(binding["contract_path"])
            if before_link is not None:
                before_link()
            os.link(temporary.name, path.name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
            if sync:
                os.fsync(parent)
        finally:
            if created:
                os.unlink(temporary.name, dir_fd=parent)


def write_once(path, value, *, pinned=False, before_link=None):
    payload = (json.dumps(value, indent=2, ensure_ascii=True) + "\n").encode()
    options = {"before_link": before_link} if before_link is not None else {}
    publish_once(path, lambda handle: handle.write(payload), pinned=pinned, **options)


def write_text_exclusive(path, text):
    with open_directory(path.parent, create=True) as directory:
        fd = os.open(path.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o666, dir_fd=directory)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)


def capture_usage_locked(root, policies=()):
    """Collect usage after a lifecycle write while the caller holds the run lock."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("ship_usage_capture", Path(__file__).with_name("ship_usage_capture.py"))
    capture = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(capture)
    try:
        capture.capture_locked(root, policies)
    except Exception as error:
        print(f"Usage capture failed: {error}", file=sys.stderr)


def init_run(run_dir, workflow, repos, description, plan_path, session_id, autonomy_bootstrap_sha256=None,
             autonomy_bootstrap_approved_at=None, autonomy_bootstrap_authorization=None):
    root = Path(run_dir).resolve()
    relative_path(root.name)
    require(workflow in {"ship", "fix"}, "Invalid workflow")
    require(root.parent == (Path.cwd() / "plans" / f".{workflow}-runs").resolve(),
            "Run directory must be directly under the workflow run directory")
    require(repos and len(repos) == len(set(repos)), "Expected unique repositories")
    for repo in repos:
        relative_path(repo)
    text(description, "description")
    require(workflow != "ship" or (plan_path and Path(plan_path).is_absolute() and Path(plan_path).is_file()),
            "Ship needs an existing absolute plan path")
    record = {"schema_version": 2, "workflow": workflow, "run_id": root.name,
              "session_id": session_id or "", "started_at": datetime.now(timezone.utc).isoformat(),
              "repos": repos, "description": description, "usage_schema_version": 1}
    if plan_path:
        record["plan_path"] = plan_path
    if autonomy_bootstrap_sha256 is not None:
        require(isinstance(autonomy_bootstrap_sha256, str) and re.fullmatch(r"[0-9a-f]{64}", autonomy_bootstrap_sha256),
                "Invalid autonomous bootstrap binding")
        record["autonomy_bootstrap_sha256"] = autonomy_bootstrap_sha256
    if autonomy_bootstrap_approved_at is not None or autonomy_bootstrap_authorization is not None:
        require(autonomy_bootstrap_sha256 is not None and autonomy_bootstrap_approved_at is not None
                and autonomy_bootstrap_authorization is not None, "Autonomous bootstrap authorization is incomplete")
        text(autonomy_bootstrap_authorization, "autonomy bootstrap authorization")
        require(timestamp(autonomy_bootstrap_approved_at) <= datetime.now(timezone.utc),
                "Autonomy authorization time cannot be in the future")
        record["autonomy_bootstrap_approved_at"] = autonomy_bootstrap_approved_at
        record["autonomy_bootstrap_authorization"] = autonomy_bootstrap_authorization
    payload = (json.dumps(record, indent=2, ensure_ascii=True) + "\n").encode()
    root.parent.mkdir(parents=True, exist_ok=True)
    root.mkdir()
    publish_once(root / "run.json", lambda handle: handle.write(payload), pinned=True, mode=0o600)
    return record


def validate_run(contract_path, attempt_id, workflow):
    contract_file = Path(contract_path).absolute()
    require(contract_file.name != workflow.slicer.DRAFT, "Slicer draft is not a lifecycle contract")
    policies = contract_read_policy(contract_file)
    resolved_contract = guard_excluded_paths(contract_file, policies, pinned=bool(policies))
    if not policies:
        resolved_contract = resolved_contract.resolve()
    root = resolved_contract.parent
    draft_path = root / workflow.slicer.DRAFT
    draft_active = False
    if guarded_exists(draft_path, policies):
        try:
            draft_active = json.loads(capture_bytes(guard_excluded_paths(draft_path, policies, pinned=True))).get("slicer_draft") is True
        except (ValueError, AttributeError):
            pass
    if draft_active:
        require(contract_file == resolved_contract == root / "contract.json"
                and guarded_exists(contract_file, policies), "Seal the slicer contract before setup validation")
    guard = lambda path: guard_excluded_paths(path.absolute(), policies, pinned=bool(policies))
    require(not guarded_exists(root / "setup-replacement.json", policies), "This setup run has been replaced")
    relative_path(attempt_id)
    require(re.fullmatch(r"[A-Za-z0-9_.-]+", attempt_id) is not None, "Invalid setup attempt ID")
    metadata_path = guard(root / "run.json")
    if policies:
        with capture_open(metadata_path) as handle:
            meta = json.load(handle)
    else:
        meta = load(metadata_path)
    require(isinstance(meta, dict) and meta.get("schema_version") == 2
            and meta.get("run_id") == root.name and meta.get("workflow") in {"ship", "fix"},
            "Invalid run metadata")
    for repo in meta.get("repos", []):
        relative_path(repo)
        reservation = root / repo / "successor-reservation.json"
        require(not guarded_exists(reservation, policies),
                "Predecessor has been reserved for a successor")
    identifier = "setup-" + attempt_id
    session = os.environ.get("CODEX_SESSION_ID") or os.environ.get("CODEX_THREAD_ID") or ""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", session):
        session = ""
    start = {"schema_version": 2, "run_id": meta["run_id"], "workflow": meta["workflow"],
             "repo": None, "phase_id": identifier, "phase": "setup", "event": "phase-start",
             "at": datetime.now(timezone.utc).isoformat(), "session_id": session}
    start_path = guard(root / "telemetry" / (identifier + "-start.json"))
    end_path = guard(root / "telemetry" / (identifier + "-end.json"))
    require(not guarded_exists(end_path, policies), "Setup attempt already exists")
    write_once(start_path, start, pinned=bool(policies))
    if guarded_exists(contract_file, policies):
        contract_source = guard(contract_file)
        opener = capture_open(contract_source) if policies else open(contract_source, "rb")
        with opener as contract_input:
            contract_hash = hashlib.file_digest(contract_input, "sha256").hexdigest()
        if _helper_access_binding is not None:
            require(contract_hash == _helper_access_binding["contract_sha256"], "Helper contract changed")
        seal = guard(root / "setup-seals" / (identifier + ".json"))
        write_once(seal, {"schema_version": 2, "run_id": meta["run_id"], "phase_id": identifier,
                          "contract_sha256": contract_hash}, pinned=bool(policies))
    try:
        value = workflow.contract(contract_path)
        require(value["run_id"] == meta["run_id"] and value["workflow"] == meta["workflow"],
                "Run metadata/contract identity mismatch")
        require(value["repos"] == meta.get("repos"), "Run metadata/contract repositories mismatch")
        workflow.validate_store_roots(value)
        if value["workflow"] == "ship":
            require(value.get("plan_path") == meta.get("plan_path"), "Run metadata/contract plan mismatch")
        schedules = value.get("slice_schedules", {})
        require(isinstance(schedules, dict) and set(schedules) <= set(value["repos"]), "Invalid slice schedules")
        for repo, declaration in schedules.items():
            require(isinstance(declaration, dict), "Invalid slice schedule declaration")
            workflow.checked_slice_schedule(value, repo, declaration.get("path"))
    except Exception as error:
        end = {**start, "event": "phase-end", "at": datetime.now(timezone.utc).isoformat(),
               "status": "failed", "end_reason": "unknown", "error": str(error),
               "start_sha256": hashlib.sha256(capture_bytes(start_path) if policies else start_path.read_bytes()).hexdigest()}
        write_once(end_path, end, pinned=bool(policies))
        raise
    end = {**start, "event": "phase-end", "at": datetime.now(timezone.utc).isoformat(),
           "status": "passed", "start_sha256": hashlib.sha256(capture_bytes(start_path) if policies else start_path.read_bytes()).hexdigest()}
    write_once(end_path, end, pinned=bool(policies))
    return end


def relative_path(value):
    require(isinstance(value, str) and bool(value), "Expected a nonempty relative path")
    path = PurePosixPath(value)
    require(not path.is_absolute() and ".." not in path.parts and ".git" not in path.parts
            and str(path) == value and value != ".", f"Unsafe relative path: {value}")
    return value


def safe_path(root, value, *, guard=Path):
    parts = relative_path(value).split("/")
    path = Path(root).joinpath(*parts)
    guard(path)
    # A final symlink is source data; a symlinked parent would escape the scoped tree.
    parent = Path(root)
    for part in parts[:-1]:
        parent /= part
        require(not parent.is_symlink(), f"Symlinked parent: {parent}")
    if any(spelling_key(part) == ".git" for part in value.split("/")):
        PathNames(root).key(value)
    return path


def guard_excluded_path(path, root, read_excludes, *, pinned=False):
    return guard_excluded_paths(path, ((Path(root).absolute(), read_excludes),) if read_excludes else (), pinned=pinned)


def open_directory(path, *, create=False):
    return descriptor_paths.open_directory(path, create=create, require=require)


def capture_lstat(path):
    return descriptor_paths.capture_lstat(path, open_directory=open_directory)


def capture_readlink(path):
    return descriptor_paths.capture_readlink(path, open_directory=open_directory)


def capture_open(path, expected=None):
    return descriptor_paths.capture_open(path, expected, open_directory=open_directory, require=require)


def capture_bytes(path):
    return descriptor_paths.capture_bytes(path, capture_open=capture_open)


def guard_excluded_paths(path, policies, *, scope=False, pinned=False):
    """Resolve symlinks one component at a time without probing an excluded path."""
    if not policies:
        return Path(path)
    return resolve_guarded(path, policy_tables(policies, pinned), scope=scope)


def guarded_exists(path, policies):
    path = Path(path).absolute()
    if not policies:
        return path.exists() or path.is_symlink()
    try:
        guard_excluded_paths(path, policies, pinned=True)
        parent = guard_excluded_paths(path.parent, policies, pinned=True)
        with open_directory(parent) as fd:
            os.stat(path.name, dir_fd=fd, follow_symlinks=False)
        return True
    except (FileNotFoundError, NotADirectoryError):
        return False


def output_run_root(path, policies=()):
    if not path:
        return None
    candidate = Path(path).absolute()
    guarded = guard_excluded_paths(candidate, policies, pinned=bool(policies))
    if not policies:
        guarded = guarded.resolve()
    for output in (guarded, candidate):
        for parent in (output, *output.parents):
            if parent.parent.name in {".ship-runs", ".fix-runs"}:
                return parent
    for parent in (guarded, *guarded.parents):
        contract = parent / "contract.json"
        if not guarded_exists(contract, policies):
            continue
        source = guard_excluded_paths(contract, policies, pinned=bool(policies))
        try:
            if policies:
                with capture_open(source) as handle:
                    value = json.load(handle)
            else:
                value = load(source)
        except (ValueError, OSError):
            continue
        if (isinstance(value, dict) and value.get("schema_version") == 2
                and value.get("workflow") in {"ship", "fix"} and value.get("run_id") == parent.name):
            return parent
    return None


def policy_tables(policies, pinned):
    merged = {}
    for root, exclusions in policies:
        merged.setdefault(Path(root), set()).update(exclusions)
    pending = [PathNames(root, tuple(paths), pinned=pinned) for root, paths in merged.items() if paths]
    names = list(pending)
    while pending:
        unresolved = []
        for table in pending:
            # Another declared root may be an alias. Defer any candidate that might enter its
            # exclusions until that root can be resolved without crossing a protected path.
            unknown = [entry for entry in pending if entry is not table]
            root = resolve_guarded(table.root, names, unknown)
            if root is None:
                unresolved.append(table)
            elif root != table.root:
                names.append(PathNames(root, table.read_excludes, pinned=pinned))
        require(len(unresolved) < len(pending), "Cannot resolve repository roots without crossing read_excludes")
        pending = unresolved
    return names


def same_path_prefix(path, other, *, pinned=False):
    length = min(len(path.parts), len(other.parts))
    prefix, other_prefix = path.parts[:length], other.parts[:length]
    if prefix == other_prefix:
        return True
    actual, expected = Path(*prefix), Path(*other_prefix)
    if spelling_key(str(actual)) != spelling_key(str(expected)):
        return False
    root_names = PathNames(expected.anchor, (expected.relative_to(expected.anchor).as_posix(),), pinned=pinned)
    return root_names.excluded(actual.relative_to(expected.anchor).as_posix())


def effective_read_excludes(root, tables, extra=()):
    """Project inherited policy exclusions into a repository without reading the excluded entries."""
    root = Path(root)
    result = set(extra)
    for table in tables:
        for item in table.read_excludes:
            protected = table.root / item
            if len(protected.parts) > len(root.parts) and same_path_prefix(protected, root, pinned=table.pinned):
                result.add("/".join(protected.parts[len(root.parts):]))
    return tuple(sorted(result))


def check_path_exclusions(path, names, *, scope=False):
    for table in names:
        if not same_path_prefix(path, table.root, pinned=table.pinned):
            continue
        relative = "/".join(path.parts[len(table.root.parts):])
        if relative:
            excluded = table.excluded(relative, include_ancestors=scope)
        else:
            excluded = scope
        require(not excluded, "Path intersects read_excludes")


def resolve_guarded(path, names, unknown_roots=(), *, scope=False):
    path = Path(path)
    require(path.is_absolute(), "Expected an absolute path")
    if any(table.pinned for table in names):
        try:
            return descriptor_paths.resolve_guarded_pinned(path, names, unknown_roots, scope=scope,
                check_path_exclusions=check_path_exclusions, spelling_key=spelling_key, require=require)
        except descriptor_paths.GuardedPathDepthLimit:
            # Keep descriptor usage bounded even for unusually deep paths or link targets.
            pass
        except OSError as error:
            if error.errno not in {errno.EMFILE, errno.ENFILE}:
                raise
            # The existing one-descriptor-at-a-time traversal can still run under a tight fd limit.
            pass
    inspect = capture_lstat if any(table.pinned for table in names) else Path.lstat
    readlink = capture_readlink if any(table.pinned for table in names) else os.readlink
    pending = list(path.parts[1:])
    current = Path(path.anchor)
    links = 0
    while pending:
        part = pending.pop(0)
        if part == ".":
            continue
        if part == "..":
            current = current.parent
            continue
        current = current / part
        check_path_exclusions(current, names, scope=scope and not pending)
        if any(spelling_key(current.as_posix()).endswith("/" + spelling_key(exclusion))
               for table in unknown_roots for exclusion in table.read_excludes):
            return None
        try:
            info = inspect(current)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode):
            links += 1
            require(links <= 40, "Too many symlinks")
            target = Path(readlink(current))
            current = Path(target.anchor) if target.is_absolute() else current.parent
            pending = list(target.parts[1:] if target.is_absolute() else target.parts) + pending
    if scope:
        check_path_exclusions(current, names, scope=True)
    return current



def scope_paths(path, *, pinned=False):
    values = json.loads(capture_bytes(path)) if pinned else load(path)
    require(isinstance(values, list), "Scope must be a JSON array")
    return sorted({relative_path(value) for value in values})


def file_state(path, *, pinned=False):
    try:
        info = capture_lstat(path) if pinned else path.lstat()
    except FileNotFoundError:
        return {"kind": "missing"}
    mode = stat.S_IMODE(info.st_mode)
    if stat.S_ISLNK(info.st_mode):
        return {"kind": "symlink", "target": capture_readlink(path) if pinned else os.readlink(path)}
    require(stat.S_ISREG(info.st_mode), f"Unsupported source kind: {path}")
    if pinned:
        with capture_open(path, info) as handle:
            sha256 = hashlib.file_digest(handle, "sha256").hexdigest()
    else:
        sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
    return {"kind": "file", "execute_bits": mode & 0o111, "sha256": sha256}


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout


def capture_once(root, scope, excludes, read_excludes=(), *, policies=()):
    explicit = {relative_path(p) for p in scope}
    forbidden = tuple(relative_path(p) for p in read_excludes)
    root = Path(root).absolute()
    declarations = (*policies, (root, forbidden)) if forbidden else policies
    tables = policy_tables(declarations, True)
    pinned = bool(tables)
    root = resolve_guarded(root, tables) if pinned else root.resolve()
    require(directory_status(root, pinned), f"Missing repo directory: {root}")
    effective_excludes = effective_read_excludes(root, tables, forbidden)
    names = PathNames(root, effective_excludes, pinned=pinned)
    tables = (names, *tables)

    def forbidden_path(path):
        return names.excluded(path, include_ancestors=True)

    require(not any(forbidden_path(p) for p in explicit), "Source scope intersects read_excludes")
    if pinned:
        for path in explicit:
            resolved = resolve_guarded(root / path, tables, scope=True)
            require(resolved.is_relative_to(root), "Source scope escapes repository through a symlink")
    tracked, others, head = set(), set(), None
    # A nested directory without its own .git remains a non-Git capture.
    git_marker = root / ".git"
    if pinned:
        guarded_marker = resolve_guarded(git_marker, tables)
        try:
            capture_lstat(guarded_marker)
        except FileNotFoundError:
            require(guarded_marker == git_marker, "Invalid Git directory pointer")
            require(bool(scope), "Non-git capture requires explicit source/dependency scope")
        else:
            tracked, others, head = restricted_git_capture(names, git_marker, tables)
    elif git_marker.exists():
        tracked = git_paths(root, "--cached")
        others = nul_paths(git(root, "ls-files", "-z", "--others", "--exclude-standard"))
        result = subprocess.run(["git", "-C", str(root), "rev-parse", "--verify", "HEAD"],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        head = result.stdout.decode().strip() if result.returncode == 0 else None
    else:
        require(bool(scope), "Non-git capture requires explicit source/dependency scope")
    exclusions = [relative_path(p) for p in (*DEFAULT_EXCLUDES, *excludes)]

    preferred = {}
    for path in sorted(tracked):
        key = names.key(path)
        require(key not in preferred, f"Git tracks multiple names for the same entry: {path}")
        preferred[key] = path
    for path in explicit | others:
        if not forbidden_path(path) and (path in explicit or not names.intersects(path, exclusions)):
            key = names.key(path)
            preferred.setdefault(key, key)
    files = {p: file_state(root / p, pinned=True) if pinned else file_state(safe_path(root, p))
             for p in sorted(preferred.values())}
    payload = {"repo_path": str(root), "head": head, "files": files}
    return {**payload, "fingerprint": digest(payload)}


def capture(root, scope, excludes=(), read_excludes=(), *, policies=()):
    first = capture_once(root, scope, excludes, read_excludes, policies=policies)
    for _ in range(4):
        second = capture_once(root, scope, excludes, read_excludes, policies=policies)
        if first == second:
            return first
        first = second
    raise ValueError("Source changed during capture; stabilize and retry")


def checked_manifest(path, *, loader=load):
    value = loader(path)
    require(isinstance(value, dict) and isinstance(value.get("files"), dict), "Invalid manifest")
    payload = {key: value[key] for key in ("repo_path", "head", "files")}
    require(value.get("fingerprint") == digest(payload), "Invalid manifest fingerprint")
    return value


def project_ignored_dependencies(path, dependencies):
    """Project a historical manifest to slice scope while checking ignored inputs remain unchanged."""
    original = checked_manifest(path)
    root = Path(original["repo_path"])
    def scan():
        names = PathNames(root)
        paths = names.keys(scope_paths(dependencies))
        original_files = names.files(original["files"])
        require(paths and paths <= original_files.keys(), "Dependencies must exist in the original manifest")
        require(not paths & names.keys(git_paths(root, "--cached")), "Cannot project tracked source files")
        result = {}
        for name in sorted(paths):
            ignored = subprocess.run(["git", "-C", str(root), "check-ignore", "-q", "--", name])
            require(ignored.returncode == 0, f"Dependency is not ignored: {name}")
            result[name] = file_state(safe_path(root, name))
        expected = {name: original_files[name] for name in paths}
        files = {name: value for name, value in original["files"].items() if names.key(name) not in paths}
        return result, expected, files

    first, expected, files = scan()
    require((first, expected, files) == scan(), "Dependencies changed during projection")
    require(first == expected, "Dependency changed since initial manifest")
    payload = {"repo_path": original["repo_path"], "head": original["head"], "files": files}
    return {**payload, "fingerprint": digest(payload)}


def match(left, right):
    require(left["repo_path"] == right["repo_path"], "Manifests refer to different repositories")
    require(left["fingerprint"] == right["fingerprint"], "Stale certification: source states differ")


def git_paths(root, *args):
    return nul_paths(git(root, "ls-files", "-z", *args))






def directory_status(path, pinned):
    try:
        info = capture_lstat(path) if pinned else path.stat()
    except FileNotFoundError:
        return False
    return stat.S_ISDIR(info.st_mode)


def git_directories(marker, guard):
    spelling = marker
    git_dir = guard(marker)
    if not directory_status(git_dir, True) and guarded_file(git_dir, guard) is not None:
        pointer = os.fsdecode(capture_bytes(git_dir)).rstrip("\r\n")
        require(pointer.startswith("gitdir: ") and pointer[8:], "Invalid Git directory pointer")
        # Relative gitdir pointers are relative to the worktree entry, including a symlinked gitfile.
        git_dir = guard(marker.parent / pointer[8:])
        spelling = git_dir
    require(directory_status(git_dir, True), "Invalid Git directory")
    common_pointer = guarded_file(git_dir / "commondir", guard)
    common = git_dir
    if common_pointer is not None:
        target = os.fsdecode(capture_bytes(common_pointer)).rstrip("\r\n")
        require(bool(target), "Invalid Git common directory pointer")
        common = guard(git_dir / target)
        require(directory_status(common, True), "Invalid Git common directory")
    return git_dir, common, spelling






def guarded_file(path, guard):
    path = guard(path)
    if path == Path(os.devnull):
        # Git permits this exact device to disable configuration or ignore files.
        return None
    try:
        mode = capture_lstat(path).st_mode
    except FileNotFoundError:
        return None
    require(stat.S_ISREG(mode), "Expected a regular Git metadata file")
    return path










def guarded_git_executable(cwd, guard):
    for directory in os.get_exec_path():
        candidate = guard(cwd / directory / "git")
        try:
            mode = capture_lstat(candidate).st_mode
        except FileNotFoundError:
            continue
        if stat.S_ISREG(mode) and mode & 0o111:
            return str(candidate)
    raise ValueError("Cannot find a permitted Git executable")


class CaptureGit(git_capture_module.CaptureGit):
    def __init__(self, scratch, names, tables):
        access = git_capture_module.GitCaptureAccess(
            capture_bytes=capture_bytes,
            capture_lstat=capture_lstat,
            capture_open=capture_open,
            directory_status=directory_status,
            git_config_path=git_config_path,
            git_wildmatch=git_wildmatch,
            guarded_file=guarded_file,
            guarded_git_executable=guarded_git_executable,
            isolated_git_env=isolated_git_env,
            isolated_index_exclusions=isolated_index_exclusions,
            nul_paths=nul_paths,
            open_directory=open_directory,
            require=require,
            resolve_guarded=resolve_guarded,
            spelling_key=spelling_key,
            tree_entries=tree_entries,
            unquote_git_path=unquote_git_path,
        )
        super().__init__(scratch, names, tables, access=access)


def restricted_git_capture(names, marker, tables):
    require(not any(key in os.environ for key in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE")),
            "Git directory overrides are unsupported with read_excludes")
    guard = lambda path: resolve_guarded(path, tables)
    git_dir, common, git_dir_spelling = git_directories(marker, guard)
    override = os.environ.get("GIT_INDEX_FILE")
    index = guarded_file(names.root / override if override else git_dir / "index", guard)
    require(not override or index is not None, "Missing overridden Git index")
    # Repository-controlled TMPDIR is another pointer that could be swapped before
    # Git starts. Use the platform's system temporary directory for this boundary.
    scratch_parent = guard(Path("/tmp"))
    require(not scratch_parent.is_relative_to(names.root), "Restricted capture needs temporary storage outside the repo")
    with tempfile.TemporaryDirectory(prefix="ship-capture-", dir=scratch_parent) as temporary:
        capture_git = CaptureGit(Path(temporary), names, tables)
        home = Path.home().absolute()
        user_config = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config").absolute()
        repo_config = common / "config"
        _, repo_format = capture_git.config(repo_config)
        repo_format = dict(repo_format)
        algorithm = repo_format.get(b"extensions.objectformat", b"sha1").lower()
        require(algorithm in (b"sha1", b"sha256"), "Unsupported Git index object format")
        refstorage = repo_format.get(b"extensions.refstorage", b"files").lower()
        require(refstorage in (b"files", b"reftable"), "Unsupported Git reference storage")
        config = b"[core]\nrepositoryformatversion = 1\n"
        if algorithm == b"sha256" or refstorage == b"reftable":
            config += b"[extensions]\nobjectformat = " + algorithm + b"\n"
        if refstorage == b"reftable":
            capture_git.reftable(git_dir, common)
            config += b"refstorage = reftable\n"
        (capture_git.common / "config").write_bytes(config)
        if refstorage == b"reftable":
            head_result = capture_git.run("rev-parse", "--verify", "HEAD")
            head = head_result.stdout.decode().strip() if head_result.returncode == 0 else None
        else:
            head = capture_git.head(git_dir, common)
        ref = capture_git.run("symbolic-ref", "--quiet", "HEAD")
        branch = ref.stdout.strip().removeprefix(b"refs/heads/") if ref.stdout.startswith(b"refs/heads/") else None

        system = capture_git.system_config()
        sources = [user_config / "git/config", home / ".gitconfig", repo_config]
        if system is not None:
            sources.insert(0, system)
        if repo_format.get(b"extensions.worktreeconfig", b"false").lower() not in (b"", b"false", b"no", b"off", b"0"):
            sources.append(git_dir / "config.worktree")
        settings = capture_git.effective_config(sources, (git_dir, git_dir_spelling), branch)
        ignorecase = settings.get(b"core.ignorecase", b"false").lower() or b"false"
        require(ignorecase in (b"", b"yes", b"no", b"true", b"false", b"on", b"off", b"1", b"0"),
                "Invalid core.ignoreCase for restricted capture")
        (capture_git.common / "config").write_bytes(config + b"[core]\nignorecase = " + ignorecase + b"\n")
        # Override the default user ignore location as well, even when that file is absent.
        capture_git.env["XDG_CONFIG_HOME"] = str(capture_git.gitdir)
        global_ignore = user_config / "git/ignore"
        if b"core.excludesfile" in settings:
            global_ignore = capture_git.config_path(settings[b"core.excludesfile"], names.root)
        excludesfile = capture_git.guarded_file(global_ignore)
        tracked = capture_git.tracked(index, git_dir, common, algorithm)
        return tracked, capture_git.untracked(tracked, common, excludesfile), head


def scoped_tracked_paths(root, paths, exclusions, *, guard=None):
    """Look up exact index entries, isolating Git from live metadata when reads are restricted."""
    includes = [f":(top,literal){name}" for name in paths]
    pathspecs = ["--", *includes, *[f":(top,exclude,literal){name}" for name in exclusions]]
    if guard is None:
        require((root / ".git").exists(), "Scope amendment requires a git repository")
        return git_paths(root, "--cached", *pathspecs)

    git_dir, common, _ = git_directories(root / ".git", guard)
    index_path = root / os.environ["GIT_INDEX_FILE"] if "GIT_INDEX_FILE" in os.environ else git_dir / "index"
    index = guarded_file(index_path, guard)
    require(index is not None, "Scope amendment needs a Git index")
    config = guarded_file(common / "config", guard)
    return isolated_index_paths(git_dir, index, config, pathspecs, includes, guard)


def isolated_index_paths(git_dir, index, config, pathspecs, includes, guard):
    # Never expose the live config, object database, worktree or Git environment to ls-files.
    env = isolated_git_env()
    scratch_parent = guard(Path("/tmp"))
    with tempfile.TemporaryDirectory(prefix="ship-index-", dir=scratch_parent) as temporary:
        scratch = Path(temporary)
        executable = guarded_git_executable(scratch, guard)
        (scratch / "objects").mkdir()
        (scratch / "refs").mkdir()
        (scratch / "HEAD").write_text("ref: refs/heads/unused\n")
        if config is not None:
            result = subprocess.run([executable, "--git-dir", str(scratch), "config", "--file", "-", "--no-includes",
                                     "--get", "extensions.objectformat"], cwd=scratch, env=env, capture_output=True,
                                    input=capture_bytes(config))
            require(result.returncode in (0, 1), "Cannot read Git index object format")
            algorithm = result.stdout.strip()
        else:
            algorithm = b""
        require(algorithm in {b"", b"sha1", b"sha256"}, "Unsupported Git index object format")
        if algorithm == b"sha256":
            (scratch / "config").write_text("[core]\nrepositoryformatversion = 1\n"
                                            "[extensions]\nobjectformat = sha256\n")
        (scratch / "index").write_bytes(capture_bytes(index))
        with open_directory(git_dir) as fd:
            entries = os.listdir(fd)
        for name in entries:
            if re.fullmatch(r"sharedindex\.(?:[0-9a-f]{40}|[0-9a-f]{64})", name):
                shared = guarded_file(git_dir / name, guard)
                require(shared is not None, "Invalid Git shared index")
                (scratch / name).write_bytes(capture_bytes(shared))
        command = [executable, "--git-dir", str(scratch), "ls-files", "-z", "--cached"]
        result = subprocess.run([*command, *pathspecs], cwd=scratch, env=env, capture_output=True)
        if result.stderr:
            # Sparse indexes can report their materialized entries without loading tree objects.
            (scratch / "info").mkdir()
            (scratch / "info/sparse-checkout").write_text("/*\n!/*/\n")
            command = [executable, "--git-dir", str(scratch), "-c", "core.sparseCheckout=true",
                       "-c", "core.sparseCheckoutCone=true", "-c", "index.sparse=true",
                       "ls-files", "-z", "--cached", "--sparse"]
            # Git's sparse matcher can drop allowed paths when an exclusion names a collapsed entry.
            # The caller already checked each literal against the policy before opening the index.
            result = subprocess.run([*command, "--", *includes], cwd=scratch, env=env, capture_output=True)
        require(result.returncode == 0 and not result.stderr,
                "Cannot verify scope amendment with the isolated Git index")
        return {os.fsdecode(path) for path in result.stdout.split(b"\0") if path}


def spelling_key(name):
    return unicodedata.normalize("NFD", name).casefold()


class PathNames:
    """Resolve alternate spellings against directory entries observed during one operation."""

    def __init__(self, root, read_excludes=(), *, pinned=False):
        self.root = Path(root)
        self.read_excludes = read_excludes
        self.pinned = pinned
        self.directories = {}
        self.keys_by_path = {}
        self.symlink_ancestors = set()
        self.real_directories = {}

    def can_list(self, directory):
        if directory not in self.real_directories:
            self.real_directories[directory] = ((directory == self.root or self.can_list(directory.parent)) and
                                                (directory_status(directory, True) if self.pinned else
                                                 not directory.is_symlink() and directory.is_dir()))
        return self.real_directories[directory]

    def directory_entries(self, directory):
        if directory not in self.directories:
            by_spelling = {}
            if self.can_list(directory):
                if self.pinned:
                    with open_directory(directory) as fd:
                        entries = os.listdir(fd)
                else:
                    entries = os.listdir(directory)
                for actual in entries:
                    by_spelling.setdefault(spelling_key(actual), set()).add(actual)
            self.directories[directory] = by_spelling
        return self.directories[directory]

    def entry(self, directory, name):
        candidates = self.directory_entries(directory).get(spelling_key(name), ())
        if name in candidates or not candidates:
            return name
        try:
            inspect = capture_lstat if self.pinned else Path.lstat
            info = inspect(directory / name)
        except FileNotFoundError:
            return name
        matches = [actual for actual in candidates if os.path.samestat(info, inspect(directory / actual))]
        require(len(matches) <= 1, f"Ambiguous filesystem spelling: {directory / name}")
        return matches[0] if matches else name

    def key(self, path):
        if path not in self.keys_by_path:
            path = relative_path(path)
            require(not self.excluded(path), "Path intersects read_excludes")
            parent, _, name = path.rpartition("/")
            directory = self.root / self.key(parent) if parent else self.root
            # Resolve only entries in real directories. A symlink is distinct source data.
            if parent and (parent in self.symlink_ancestors or
                           (not self.can_list(directory) if self.pinned else directory.is_symlink())):
                self.symlink_ancestors.add(path)
                actual = name
            else:
                actual = self.entry(directory, name)
                require(spelling_key(actual) != ".git" or self.entry(directory, ".git") != actual,
                        f"Unsafe relative path: {path}")
            self.keys_by_path[path] = relative_path((directory / actual).relative_to(self.root).as_posix())
        return self.keys_by_path[path]

    def keys(self, paths):
        return {self.key(path) for path in paths}

    def spellings(self, paths):
        result = {}
        for path in paths:
            key = self.key(path)
            result.setdefault(key, {key}).add(path)
        return result

    def intersects(self, path, exclusions, include_ancestors=False):
        parts = path.split("/")
        for exclusion in sorted(exclusions, key=lambda name: name.count("/")):
            excluded = exclusion.split("/")
            if len(parts) < len(excluded) and not include_ancestors:
                continue
            length = min(len(parts), len(excluded))
            prefix, other = "/".join(parts[:length]), "/".join(excluded[:length])
            if prefix == other:
                return True
            if spelling_key(prefix) != spelling_key(other):
                continue
            # Stop at the first distinct parent before looking up anything below it.
            if all(part == expected or self.key("/".join(parts[:i])) == self.key("/".join(excluded[:i]))
                   for i, (part, expected) in enumerate(zip(parts[:length], excluded[:length]), 1)):
                return True
        return False

    def files(self, files):
        result = {}
        for path, recorded in files.items():
            require(not self.excluded(path, include_ancestors=True),
                    "Manifest path intersects read_excludes")
            key = self.key(path)
            require(key not in result or result[key] == recorded, f"Conflicting manifest entries for {key}")
            result[key] = recorded
        return result

    def excluded(self, path, *, include_ancestors=False):
        """Check read exclusions without probing possible aliases of a protected entry."""
        return self.excluded_prefix(path, include_ancestors=include_ancestors) is not None

    def excluded_prefix(self, path, *, include_ancestors=False):
        parts = path.split("/")
        for exclusion in sorted(self.read_excludes, key=lambda name: name.count("/")):
            excluded = exclusion.split("/")
            if len(parts) < len(excluded) and not include_ancestors:
                continue
            prefix = list(zip(parts, excluded))
            if any(spelling_key(part) != spelling_key(expected) for part, expected in prefix):
                continue
            directory = self.root
            for part, expected in prefix:
                if part != expected:
                    entries = self.directory_entries(directory).get(spelling_key(part), ())
                    if part in entries and expected in entries:
                        break
                    # An absent spelling could be an alias. Do not stat it to find out.
                    if part not in entries:
                        part = expected
                directory /= part
            else:
                return "/".join(parts[:len(prefix)])
        return None

    def changed(self, before, after, *, missing=None):
        left, right = self.files(before["files"]), self.files(after["files"])
        return {path for path in left.keys() | right.keys() if left.get(path, missing) != right.get(path, missing)}


def same_source(left, right, read_excludes=()):
    """Compare source across captures while retaining each manifest's exact fingerprint."""
    if left["repo_path"] != right["repo_path"] or left["head"] != right["head"]:
        return False
    if left["files"] == right["files"]:
        return True
    return not PathNames(left["repo_path"], read_excludes).changed(left, right)


def match_source(left, right, read_excludes=()):
    require(left["repo_path"] == right["repo_path"], "Manifests refer to different repositories")
    require(same_source(left, right, read_excludes), "Stale certification: source states differ")


def baseline_access():
    return baseline_module.BaselineAccess(
        PathNames=PathNames,
        baseline_record=baseline_record,
        capture_bytes=capture_bytes,
        capture_lstat=capture_lstat,
        digest=digest,
        file_state=file_state,
        guard_excluded_paths=guard_excluded_paths,
        guarded_exists=guarded_exists,
        load=load,
        open_directory=open_directory,
        relative_path=relative_path,
        require=require,
        safe_path=safe_path,
        spelling_key=spelling_key,
        write_once=write_once,
    )


def baseline_record(root, directory, path, *, guard=Path, pinned=False):
    return baseline_module.baseline_record(root, directory, path, guard=guard, pinned=pinned, access=baseline_access())


def baseline_marker_directory(directory):
    return baseline_module.marker_directory(directory)


def baseline(root, directory, path, *, pinned_directory=None, policies=()):
    return baseline_module.baseline(root, directory, path, pinned_directory=pinned_directory, policies=policies, access=baseline_access())


def delta(root, directory, scope):
    return baseline_module.delta(root, directory, scope, access=baseline_access())


def text(value, field):
    require(isinstance(value, str) and bool(value.strip()), f"Missing {field}")


def findings(value, repo, round_number, manifest=None, prior=()):
    return artifact_validation.findings(value, repo, round_number, manifest, prior, require=require, text=text, relative_path=relative_path, severities=SEVERITIES)


def applied(value, review):
    return artifact_validation.applied(value, review, require=require, text=text)


def evidence(value, final, read_excludes=(), *, historical=False, guard=Path, loader=load, file_check=None):
    return artifact_validation.evidence(value, final, read_excludes, historical=historical, guard=guard, loader=loader, file_check=file_check, require=require, text=text, checked_manifest=checked_manifest, match=match, match_source=match_source)


def autonomous_publication_guard(workflow, contract):
    binding = controller_binding.current()
    if (not isinstance(binding, dict) or binding.get("contract_path") != contract
            or not binding.get("contract_sha256")):
        raise ValueError("Autonomous publication requires the selected controller binding")
    journal = workflow.agent_implementation_proof_module.agent.operation_journal
    deadline = journal.autonomous_deadline(contract)
    if deadline is None:
        raise ValueError("Original autonomous deadline is unavailable")
    def before_link():
        if journal.autonomous_deadline(contract) != deadline or datetime.now(timezone.utc) >= deadline:
            raise TimeoutError("Original autonomous deadline reached or changed")
    return before_link, deadline


def main():
    import importlib.util
    spec = importlib.util.spec_from_file_location("ship_state_cli", Path(__file__).resolve().parent.parent / "lib" / "state_cli.py")
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    parser = cli.build_parser(__doc__, END_REASONS)
    args = parser.parse_args()
    if getattr(args, "access_binding_stdin", False):
        require(args.command != "record-evidence" or args.batch != "-",
                "Evidence batch stdin cannot share the helper binding stream")
        raw_binding = sys.stdin.read(1048577)
        require(len(raw_binding) <= 1048576, "Helper access binding is too large")
        configure_helper_binding(json.loads(raw_binding))
        require(Path(args.contract).absolute() == Path(_helper_access_binding["contract_path"]),
                "Helper access binding names a different contract")
        with controller_binding.scope(args.contract, _helper_access_binding["inherited_policy"],
                                      _helper_access_binding["contract_sha256"]):
            return main_dispatch(args)
    return main_dispatch(args)


def main_dispatch(args):
    if args.command != "replace-setup" and getattr(args, "contract", None):
        publication_guard, lock_deadline = (autonomous_publication_guard(load_workflow(), args.contract)
                                            if getattr(args, "autonomous_deadline", False) else (None, None))
        policies = contract_read_policy(args.contract)
        source = guard_excluded_paths(Path(args.contract).absolute(), policies, pinned=bool(policies))
        if not policies:
            source = source.resolve()
        root = source.parent
        guard_excluded_paths(root, policies, pinned=bool(policies))
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if lock_deadline is None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            else:
                while True:
                    publication_guard()
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        time.sleep(.05)
            try:
                if publication_guard is not None:
                    publication_guard()
                result = dispatch(args)
                if _helper_access_binding is not None:
                    contract_read_policy(args.contract)
                return result
            finally:
                if args.command in {"validate-run", "phase", "transition", "complete", "amend-requirements"}:
                    try:
                        if _helper_access_binding is not None:
                            contract_read_policy(args.contract)
                    except (OSError, ValueError):
                        pass
                    else:
                        capture_usage_locked(root, policies)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
    output = getattr(args, "out", None) or (getattr(args, "baseline", None) if args.command == "baseline" else None)
    explicit = ((args.repo, tuple(args.read_exclude)),) if getattr(args, "read_exclude", None) else ()
    lexical_root = None
    if output:
        candidate = Path(output).absolute()
        lexical_root = next((parent for parent in (candidate, *candidate.parents)
                             if parent.parent.name in {".ship-runs", ".fix-runs"}), None)
    if lexical_root is not None:
        contract_file = lexical_root / "contract.json"
        guard_excluded_paths(contract_file, explicit, pinned=bool(explicit))
        explicit = (*explicit, *contract_read_policy(contract_file))
    if output:
        resolved_output = guard_excluded_paths(Path(output).absolute(), explicit, pinned=bool(explicit))
        if not explicit:
            resolved_output = resolved_output.resolve()
        if args.command == "baseline":
            args.baseline = str(resolved_output)
        else:
            args.out = str(resolved_output)
    root = output_run_root(output, explicit)
    if root is not None:
        contract_file = root / "contract.json"
        guard_excluded_paths(contract_file, explicit, pinned=bool(explicit))
        policies = (*explicit, *contract_read_policy(contract_file))
        args._read_policy = policies
        guard_excluded_paths(root, policies, pinned=bool(policies))
        guard_excluded_paths(Path(output).absolute(), policies, pinned=bool(policies))
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            require(not guarded_exists(root / "setup-replacement.json", policies), "This setup run has been replaced")
            if guarded_exists(contract_file, policies):
                path = guard_excluded_paths(contract_file, policies, pinned=bool(policies))
                if policies:
                    with capture_open(path) as handle:
                        record = json.load(handle)
                else:
                    record = load(path)
                for repo in record.get("repos", []):
                    relative_path(repo)
                    require(not guarded_exists(root / repo / "successor-reservation.json", policies),
                            "Predecessor has been reserved for a successor")
            return dispatch(args)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
    return dispatch(args)


def load_workflow():
    """Load the lifecycle implementation from the installed helper directory."""
    path = Path(__file__).resolve().with_name("ship_workflow.py")
    spec = importlib.util.spec_from_file_location("ship_workflow", path)
    workflow = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(workflow)
    if _helper_access_binding is not None:
        workflow.configure_helper_binding(_helper_access_binding)
    return workflow


def dispatch(args):
    if args.command == "review-rubric":
        if args.contract:
            workflow = load_workflow()
            contract = workflow.contract(args.contract)
            require(args.repo in contract["repos"], "Unknown rubric repo")
            repo = Path(contract["repo_paths"][args.repo])
            policies = contract_read_policy(args.contract)
        else:
            require(not args.repo, "--repo requires --contract")
            repo = Path(args.repo_path)
            require(repo.is_absolute() and repo.is_dir(), "--repo-path must be an absolute directory")
            policies = ()
        project = repo / ".agents/skills/review/SKILL.md"
        project = guard_excluded_paths(project, policies, pinned=bool(policies))
        if policies:
            exists = guarded_exists(project, policies)
        else:
            try:
                os.lstat(project)
                exists = True
            except FileNotFoundError:
                exists = False
        if exists:
            selected, source = project, "project"
        else:
            selected, source = Path(__file__).resolve().parent.parent / "DEFAULT-REVIEW.md", "default"
        selected = guard_excluded_paths(selected, policies, pinned=bool(policies))
        if not policies:
            selected = selected.resolve(strict=True)
        with capture_open(selected) as handle:
            content = handle.read().decode("utf-8")
        ids = re.findall(r"^## ([a-z][a-z0-9-]*)$", content, re.M) if source == "default" else None
        if source == "default":
            require(ids and len(ids) == len(set(ids)), "Invalid default rubric IDs")
        print(json.dumps({"source": source, "path": str(selected.absolute()), "content": content, "ids": ids}))
        return
    if args.command == "init-run":
        print(json.dumps(init_run(args.run_dir, args.workflow, args.repo, args.description, args.plan_path, args.session_id,
                                  args.autonomy_bootstrap_sha256, args.autonomy_bootstrap_approved_at,
                                  args.autonomy_bootstrap_authorization)))
        return
    if args.command in {"usage-session", "usage-dispatch"}:
        import importlib.util
        root = Path(args.run_dir).absolute()
        require(not root.is_symlink() and root.parent.resolve() in {(Path.cwd() / "plans/.ship-runs").resolve(),
                                (Path.cwd() / "plans/.fix-runs").resolve()}, "Invalid usage run directory")
        root = root.resolve()
        relative_path(root.name)
        require(not args.session_id or re.fullmatch(r"[A-Za-z0-9_-]+", args.session_id), "Invalid session ID")
        bootstrap = read_policy_input(json.loads(args.read_policy)) if args.read_policy else ()
        guard_excluded_paths(root, bootstrap, scope=True, pinned=bool(bootstrap))
        guard_excluded_paths(root / "contract.json", bootstrap, pinned=bool(bootstrap))
        draft_path = root / "slicer-draft.json"
        guard_excluded_paths(draft_path, bootstrap, pinned=bool(bootstrap))
        if draft_path.is_file() and not (root / "contract.json").exists():
            require(args.read_policy is not None, "Pre-contract usage commands require the slicer read policy")
            with capture_open(draft_path) as handle:
                draft = json.load(handle)
            require(isinstance(draft, dict) and draft.get("slicer_draft") is True, "Invalid slicer draft")
            require(bootstrap == read_policy_input(draft), "Slicer read policy differs from the draft")
        with open_directory(root) as fd:
            fcntl.flock(fd, fcntl.LOCK_EX)
            metadata_path = guard_excluded_paths(root / "run.json", bootstrap, pinned=bool(bootstrap))
            with capture_open(metadata_path) as handle:
                meta = json.load(handle)
            require(isinstance(meta, dict) and meta.get("usage_schema_version") == 1 and meta.get("run_id") == root.name,
                    "Run does not support persisted usage")
            policies = (*bootstrap, *contract_read_policy(root / "contract.json"))
            guard_excluded_paths(root, policies, pinned=bool(policies))
            guard_excluded_paths(root / "usage.json", policies, pinned=bool(policies))
            guard_excluded_paths(root / "setup-replacement.json", policies, pinned=bool(policies))
            spec = importlib.util.spec_from_file_location("ship_usage_store", Path(__file__).with_name("ship_usage_store.py"))
            usage_store = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(usage_store)
            if args.command == "usage-session":
                record = {"kind": "session", "event": args.event, "host": args.host,
                          "session_id": args.session_id or None, "at": datetime.now(timezone.utc).isoformat(),
                          "reason": None if args.session_id else "Host session ID unavailable",
                          "host_reason": "Host not identified" if args.host == "unknown" else None}
            else:
                require(re.fullmatch(r"[A-Za-z0-9_.-]+", args.phase_id) and args.phase_id not in {".", ".."},
                        "Invalid phase ID")
                text(args.agent_id, "agent_id")
                if args.tool_use_id is not None:
                    text(args.tool_use_id, "tool_use_id")
                start_path = guard_excluded_paths(root / "telemetry" / (args.phase_id + "-start.json"),
                                                  policies, pinned=True)
                with capture_open(start_path) as handle:
                    start = json.load(handle)
                require(isinstance(start, dict) and start.get("event") == "phase-start" and start.get("run_id") == root.name
                        and start.get("phase_id") == args.phase_id, "Invalid phase start")
                require(not start.get("session_id") or not args.session_id or start["session_id"] == args.session_id,
                        "Session ID conflicts with phase start")
                session = args.session_id or start.get("session_id") or None
                role = {"implement": "implementer", "review-fix": "implementer", "gate-fix": "implementer", "matrix-refresh": "implementer",
                        "review": "reviewer", "checker": "plan-checker", "static-check": "plan-checker",
                        "slicer": "slicer"}.get(start.get("phase"))
                configured_model = usage_store.configured_model(root.parents[2], Path(__file__).resolve().parent,
                                                                guard_excluded_paths, capture_open, policies, role, args.host)
                record = {"kind": "phase_binding", "host": args.host, "phase_id": args.phase_id,
                          "session_id": session, "agent_id": args.agent_id, "tool_use_id": args.tool_use_id,
                          "role": role, "configured_model": configured_model,
                          "missing": {key: "Host did not provide this identifier" for key, value in
                                      (("session_id", session), ("tool_use_id", args.tool_use_id)) if not value}}
                if configured_model is None:
                    record["missing"]["configured_model"] = "Role or configured model unavailable at dispatch"
            usage_store.merge_locked(root, meta["run_id"], [record])
            capture_usage_locked(root, policies)
            print(json.dumps(record))
        return
    if args.command in {"validate-run", "slicer-proposal", "seal-slicer-contract"}:
        workflow = load_workflow()
        result = (validate_run(args.contract, args.attempt_id, workflow) if args.command == "validate-run"
                  else workflow.slicer.execute(workflow, args))
        print(json.dumps(result))
        return
    if args.command == "replace-setup":
        workflow = load_workflow()
        policy_bytes = args.read_policy.encode("utf-8")
        policy_path = None
        if Path(args.read_policy).is_absolute():
            require(args.bootstrap_read_policy is not None,
                    "A read-policy file requires an inline bootstrap read policy")
            bootstrap = read_policy_input(json.loads(args.bootstrap_read_policy))
            policy_path = Path(args.read_policy)
            guarded = guard_excluded_paths(policy_path, bootstrap, pinned=bool(bootstrap))
            if not bootstrap:
                guarded = guarded.resolve()
            policy_bytes = capture_bytes(guarded)
        policy_sha256 = hashlib.sha256(policy_bytes).hexdigest()
        policies = read_policy_input(json.loads(policy_bytes))
        if policy_path is not None:
            supplied = {(root, path) for root, paths in bootstrap for path in paths}
            required = {(root, path) for root, paths in policies for path in paths}
            require(required <= supplied, "Bootstrap read policy omits a file policy exclusion")
            policies = bootstrap
        else:
            require(args.bootstrap_read_policy is None, "Inline read policy cannot use a separate bootstrap policy")
        def pinned_reference(reference):
            path, separator, digest = reference.rpartition("@")
            require(separator and Path(path).is_absolute() and re.fullmatch(r"[0-9a-f]{64}", digest),
                    "Legacy repair evidence and allowed signers need ABS_PATH@SHA256")
            return {"path": path, "sha256": digest}

        require(bool(args.legacy_repair_recovery) == bool(args.legacy_host_signers),
                "Legacy repair recovery requires an independently provisioned --legacy-host-signers file")
        legacy_recovery = [{**pinned_reference(reference),
                            "allowed_signers": pinned_reference(args.legacy_host_signers)}
                           for reference in args.legacy_repair_recovery]
        require(len({reference["path"] for reference in legacy_recovery}) == len(legacy_recovery),
                "Duplicate legacy repair recovery path")
        result = workflow.replace_setup(args.contract, args.successor_draft, args.reason,
                                        bootstrap_policy=policies, check=args.check,
                                        expected_check=args.expect_check_sha256, policy_sha256=policy_sha256,
                                        policy_path=policy_path, excluded_related_runs=args.exclude_related_run,
                                        legacy_recovery=legacy_recovery)
        print(json.dumps(result))
        if result.get("status") == "blocked":
            sys.exit(1)
        return
    if args.command in {"slice-transition", "slice-gate", "batch-start", "batch-barrier"}:
        workflow = load_workflow()
        if args.command == "batch-start":
            workflow.batch_start(args.contract, args.repo, args.schedule, args.member, args.base, args.baseline,
                                 scope_paths(args.scope) if args.scope else [], args.out)
        elif args.command == "batch-barrier":
            workflow.batch_barrier(args.contract, args.repo, args.schedule, args.start, args.manifest, args.results,
                                   args.out)
        elif args.command == "slice-transition":
            workflow.slice_transition(args.contract, args.repo, args.slice, args.schedule, args.file, args.out)
        else:
            workflow.slice_gate(args.contract, args.repo, args.schedule, args.initial, args.manifest, args.out,
                                args.amendment)
    elif args.command == "validate-slices":
        workflow = load_workflow()
        print(json.dumps(workflow.slice_schedule(args.contract, args.repo, args.file), indent=1))
    elif args.command in {"validate-contract", "validate-history", "review-budget", "review-fix-next", "transition", "validate-submission", "snapshot-deliverables", "amend-requirements",
                          "complete", "packet", "phase", "record-evidence", "digest"}:
        workflow = load_workflow()
        if args.command == "amend-requirements":
            value = workflow.contract(args.contract)
            approval = workflow.guarded_load(workflow.absolute_file(args.file, value), value)
            print(json.dumps(workflow.register_fix_amendment(args.contract, approval), indent=2))
        elif args.command == "snapshot-deliverables":
            value = workflow.contract(args.contract)
            item = workflow.selected_slice(value, args.repo, args.slice, args.schedule)
            print(workflow.snapshot_deliverables(args.contract, args.repo, args.out_dir, slice_item=item))
        elif args.command == "validate-submission":
            value = workflow.contract(args.contract)
            final = workflow.manifest(value, args.repo, args.manifest)
            events = workflow.history(Path(args.contract).resolve().parent / args.repo)
            if events:
                current = events[-1][2]
                scope = sorted(set(current.get("scope", [])) | set(current.get("source_scope", [])))
                workflow.fresh(value, args.repo, args.manifest, scope, current.get("excludes", []))
            errors = workflow.submission_evidence_errors(value, args.repo, args.matrix, final,
                                                          "rows" if args.slice else "criteria")
            require(not errors, "Invalid submission:\n" + "\n".join(errors))
            item = workflow.selected_slice(value, args.repo, args.slice, args.schedule)
            if item is not None:
                workflow.slice_matrix(value, args.repo, item, args.matrix, final)
            else:
                workflow.matrix(value, args.repo, args.matrix, final)
            workflow.validate_deliverables(value, args.repo, args.deliverable_manifest, slice_item=item)
            print(json.dumps({"status": "valid", "repo": args.repo, "slice": args.slice}))
        elif args.command == "validate-contract":
            value = workflow.contract(args.contract)
            workflow.validate_store_roots(value)
            schedules = value.get("slice_schedules", {})
            require(isinstance(schedules, dict) and set(schedules) <= set(value["repos"]), "Invalid slice schedules")
            for repo, declaration in schedules.items():
                require(isinstance(declaration, dict), "Invalid slice schedule declaration")
                workflow.slice_schedule(args.contract, repo, declaration.get("path"))
        elif args.command == "validate-history":
            result = (workflow.audit_slice_history(args.contract, args.repo, args.slice, strict=True) if args.slice
                      else workflow.validate_history(args.contract, args.repo))
            print(json.dumps(result, indent=2))
        elif args.command == "review-budget":
            print(json.dumps(workflow.review_budget_status(args.contract, args.repo, args.slice), indent=2))
        elif args.command == "review-fix-next":
            result = workflow.review_fix_next(args.contract, args.repo, args.capsule_path,
                                              args.blocked_phase_id, args.retry_phase_id,
                                              failed_retry_phase_id=args.failed_retry_phase_id)
            print(json.dumps(result, indent=2, ensure_ascii=False))
            if result["status"] != "ready":
                sys.exit(1)
            return
        elif args.command == "transition":
            before_link, lock_deadline = None, None
            if args.autonomous_deadline:
                before_link, lock_deadline = autonomous_publication_guard(workflow, args.contract)
            workflow.transition(args.contract, args.repo, args.file, args.out, before_link=before_link,
                                lock_deadline=lock_deadline)
        elif args.command == "complete":
            workflow.complete(args.contract, args.out)
        elif args.command == "packet":
            workflow.packet(args.contract, args.repo, args.scope, args.baseline, args.out)
        elif args.command == "record-evidence":
            if args.autonomous_deadline and args.batch:
                raise ValueError("Autonomous evidence publication does not support batch mode")
            before_link = (autonomous_publication_guard(workflow, args.contract)[0]
                           if args.autonomous_deadline else None)
            if args.batch:
                if args.batch == "-":
                    raw = sys.stdin.read()
                else:
                    policies = contract_read_policy(args.contract)
                    path = guard_excluded_paths(Path(args.batch).absolute(), policies, pinned=bool(policies))
                    if policies:
                        with capture_open(path) as handle:
                            raw = handle.read().decode("utf-8")
                    else:
                        with path.open(encoding="utf-8") as handle:
                            raw = handle.read()
                data = json.loads(raw)
                records = data["records"] if isinstance(data, dict) else data
                results, ok = workflow.record_evidence_batch(args.contract, records, args.stop_on_fail)
                print(json.dumps(results, separators=(",", ":"), ensure_ascii=False))
                if not ok:
                    sys.exit(1)
                return
            elif args.from_file:
                if not args.repo or not args.out:
                    raise ValueError("record-evidence needs --repo and --out (or --batch)")
                workflow.record_evidence(args.contract, args.repo, args.from_file, args.out, before_link=before_link)
            else:
                if not args.repo or not args.out:
                    raise ValueError("record-evidence needs --repo and --out (or --batch)")
                if not args.claim_id or not args.claim_assertion:
                    raise ValueError("record-evidence needs --from-file or --claim-id/--claim-assertion")
                record = {"claims": [{"id": args.claim_id, "assertion": args.claim_assertion}]}
                values = {"kind": args.kind, "producer": args.producer, "status": args.status,
                          "command": args.evidence_command, "exit_code": args.exit_code,
                          "assertion": args.assertion, "environment": args.environment,
                          "data_scope": args.data_scope, "before_manifest": args.before_manifest,
                          "after_manifest": args.after_manifest, "reason": args.reason}
                record.update({key: value for key, value in values.items() if value is not None})
                if args.artifact:
                    record["artifact_paths"] = args.artifact
                workflow.record_evidence_record(args.contract, args.repo, record, args.out, before_link=before_link)
        elif args.command == "phase":
            before_link, lock_deadline = (autonomous_publication_guard(workflow, args.contract)
                                          if args.autonomous_deadline else (None, None))
            if args.file:
                value = workflow.contract(args.contract)
                request = workflow.guarded_load(workflow.absolute_file(args.file, value), value)
                require(request.get("phase") != "requirement-check", "Requirement checks must run through the runner")
                workflow.phase_from_record(args.contract, request, args.out, before_link=before_link,
                                           lock_deadline=lock_deadline)
            else:
                if not args.phase_id:
                    raise ValueError("phase needs --file or --phase-id")
                require(args.phase != "requirement-check", "Requirement checks must run through the runner")
                workflow.phase_from_flags(
                    args.contract, args.out, phase_id=args.phase_id, phase=args.phase,
                    event=args.event, repo=args.repo, status=args.status,
                    end_reason=args.end_reason, agent_id=args.agent_id, round=args.round, attempt=args.attempt,
                    session_id=args.session_id, at=args.at, action=args.action,
                    previous_state_path=args.previous_state_path,
                    previous_state_sha256=args.previous_state_sha256,
                    gate_reservation_state_path=args.gate_reservation_state_path,
                    gate_reservation_state_sha256=args.gate_reservation_state_sha256,
                    integration_checkpoint_path=args.integration_checkpoint_path,
                    integration_checkpoint_sha256=args.integration_checkpoint_sha256,
                    checkpoint_path=args.checkpoint_path, capsule_path=args.capsule_path, slice_id=args.slice_id,
                    agent_operation_path=args.agent_operation_path,
                    review_source_policy=args.review_source_policy,
                    checker_evidence_paths=args.checker_evidence_paths,
                    repair_recovery_path=args.repair_recovery_path,
                    recovery_phase_id=args.recovery_phase_id, finding_id=args.finding_id,
                    tool_use_id=args.tool_use_id, before_link=before_link, lock_deadline=lock_deadline)
        elif args.command == "digest":
            result = (workflow.digest_all_repos(args.contract, args.verbose) if args.all_repos
                      else workflow.digest(args.contract, args.repo, args.verbose))
            if args.verbose:
                print(json.dumps(result, indent=2, ensure_ascii=False))
            else:
                print(json.dumps(result, separators=(",", ":"), ensure_ascii=False))
            if result.get("status") != "ok":
                sys.exit(1)
            return
        else:
            raise AssertionError(args.command)
    else:
        access = state_operations.StateOperationsAccess(
            applied=applied,
            baseline=baseline,
            capture=capture,
            checked_manifest=checked_manifest,
            delta=delta,
            evidence=evidence,
            findings=findings,
            guard_excluded_path=guard_excluded_path,
            load=load,
            match=match,
            project_ignored_dependencies=project_ignored_dependencies,
            scope_paths=scope_paths,
            write_once=write_once
        )
        return state_operations.dispatch(args, access=access)
    print("OK: " + args.command)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, KeyError, TypeError, subprocess.CalledProcessError) as error:
        print(f"Blocked: {error}", file=sys.stderr)
        sys.exit(1)
