"""Discover and stage referring Markdown documents without changing live files."""

import hashlib
import html
import importlib.util
import io
import json
import errno
import os
import codecs
import secrets
import re
from pathlib import Path
import stat
from urllib.parse import unquote


def load(name):
    spec = importlib.util.spec_from_file_location("ship_archive_indexes_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


links = load("plan_links")
_CONTROL_DIRS = {".git", ".agents", ".codex", ".claude", ".ship-runs", ".fix-runs", ".bootstrap-operations"}
_MAX_PREVIEW_BYTES = 32 * 1024 * 1024
_MAX_LINE_CHARS = 4 * 1024 * 1024


def markdown_encoding(data):
    """Select an encoding without consuming or changing its byte-order marker."""
    if data.startswith(codecs.BOM_UTF32_LE):
        encoding = "utf-32-le"
    elif data.startswith(codecs.BOM_UTF32_BE):
        encoding = "utf-32-be"
    elif data.startswith(codecs.BOM_UTF16_LE):
        encoding = "utf-16-le"
    elif data.startswith(codecs.BOM_UTF16_BE):
        encoding = "utf-16-be"
    else:
        encoding = "utf-8"
    return encoding


def decode_markdown(data):
    """Decode common BOM-marked Unicode while preserving its exact byte order."""
    encoding = markdown_encoding(data)
    text = data.decode(encoding)
    if "\0" in text:
        raise ValueError("Markdown contains NUL characters or has an unknown encoding")
    return text, encoding


def permitted(path, tables, state):
    """Check exclusions before stat or opening a directory entry."""
    try:
        state.check_path_exclusions(path, tables)
        return True
    except ValueError as error:
        if str(error) == "Path intersects read_excludes":
            return False
        raise


def check_deadline(deadline):
    if deadline is not None:
        from datetime import datetime, timezone
        if datetime.now(timezone.utc) >= deadline:
            raise TimeoutError("Autonomous deadline reached while scanning archive references")


def pinned_sha(path, *, state, deadline=None):
    """Hash through a pinned regular-file descriptor without following links."""
    digest = hashlib.sha256()
    with state.capture_open(Path(path)) as handle:
        before = os.fstat(handle.fileno())
        while True:
            check_deadline(deadline)
            chunk = handle.read(65536)
            if not chunk:
                break
            digest.update(chunk)
        after = os.fstat(handle.fileno())
    state.require((before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                  == (after.st_size, after.st_mtime_ns, after.st_ctime_ns),
                  "Archive referring document changed while reading")
    return digest.hexdigest()


def stream_reference(path, info, filename, *, state, deadline):
    """Scan a large file incrementally without accepting an unverified encoding."""
    found = False
    with state.capture_open(path, expected=info) as source:
        before = os.fstat(source.fileno())
        encoding = markdown_encoding(source.read(4))
        source.seek(0)
        reader = io.TextIOWrapper(source, encoding=encoding, newline="")
        try:
            while True:
                check_deadline(deadline)
                line = reader.readline(_MAX_LINE_CHARS + 1)
                if not line:
                    break
                if len(line) > _MAX_LINE_CHARS:
                    raise ValueError("Markdown line needs a streamed long-line parser")
                if "\0" in line:
                    raise ValueError("Markdown contains NUL characters or has an unknown encoding")
                if state.spelling_key(filename) in state.spelling_key(unquote(html.unescape(line))):
                    found = True
            after = os.fstat(source.fileno())
        finally:
            reader.detach()
    state.require((before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                  == (after.st_size, after.st_mtime_ns, after.st_ctime_ns),
                  "Archive referring document changed while reading")
    return found


def discover(project, value, source, destination, *, workflow, deadline=None):
    """Return current referring documents and ambiguous candidates under permitted roots."""
    state = workflow.state
    policies = workflow.read_policy(value)
    tables = state.policy_tables(policies, pinned=True)
    roots = []
    for candidate in (Path(project), *(Path(path) for path in value.get("repo_paths", {}).values())):
        guarded = state.guard_excluded_paths(candidate, policies, pinned=True)
        state.require(guarded == candidate and guarded.is_absolute(), "Archive scan root must be canonical")
        if not any(guarded.is_relative_to(existing) for existing in roots):
            roots = [existing for existing in roots if not existing.is_relative_to(guarded)]
            roots.append(guarded)
    results = []
    for root in sorted(roots):
        stack = [root]
        while stack:
            check_deadline(deadline)
            directory = stack.pop()
            with state.open_directory(directory) as fd:
                names = sorted(os.listdir(fd), reverse=True)
                for name in names:
                    if name.casefold() in _CONTROL_DIRS:
                        continue
                    path = directory / name
                    if not permitted(path, tables, state):
                        continue
                    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    if stat.S_ISLNK(info.st_mode):
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        stack.append(path)
                        continue
                    if not stat.S_ISREG(info.st_mode) or path.suffix.casefold() != ".md" or path == source:
                        continue
                    state.guard_excluded_paths(path, policies, pinned=True)
                    if info.st_size > _MAX_PREVIEW_BYTES:
                        try:
                            candidate = stream_reference(path, info, source.name, state=state, deadline=deadline)
                        except (ValueError, UnicodeError) as error:
                            if str(error) in {"Source or metadata changed while opening a file",
                                              "Archive referring document changed while reading"}:
                                raise
                            results.append({"path": str(path), "before_sha256": pinned_sha(path, state=state, deadline=deadline),
                                            "unresolved": str(error)})
                            continue
                        if candidate:
                            results.append({"path": str(path), "before_sha256": pinned_sha(path, state=state, deadline=deadline),
                                            "streamed": True})
                        continue
                    with state.capture_open(path, expected=info) as handle:
                        before = os.fstat(handle.fileno())
                        data = handle.read()
                        after = os.fstat(handle.fileno())
                    state.require((before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                                  == (after.st_size, after.st_mtime_ns, after.st_ctime_ns),
                                  "Archive referring document changed while reading")
                    try:
                        text, encoding = decode_markdown(data)
                    except (ValueError, UnicodeError) as error:
                        results.append({"path": str(path), "before_sha256": hashlib.sha256(data).hexdigest(),
                                        "unresolved": "Markdown reference scan needs a supported encoding: " + str(error)})
                        continue
                    if state.spelling_key(source.name) not in state.spelling_key(unquote(html.unescape(text))):
                        continue
                    try:
                        bom = "\ufeff" if text.startswith("\ufeff") else ""
                        changed, count = links.retarget(text[len(bom):], str(path), str(source), str(destination))
                        if count:
                            results.append({"path": str(path), "before_sha256": hashlib.sha256(data).hexdigest(),
                                            "after": bom + changed, "encoding": encoding, "links": count})
                        else:
                            results.append({"path": str(path), "before_sha256": hashlib.sha256(data).hexdigest(),
                                            "unresolved": "Potential plan mention needs semantic inspection"})
                    except (ValueError, UnicodeError) as error:
                        results.append({"path": str(path), "before_sha256": hashlib.sha256(data).hexdigest(),
                                        "unresolved": str(error)})
    return sorted(results, key=lambda item: item["path"])


def stage_streamed(item, source, destination, root, value, *, workflow, deadline):
    """Prepare a large Markdown document with bounded memory and pinned descriptors."""
    state = workflow.state
    path = Path(item["path"])
    preview_dir = root / "archive/index-previews"
    policies = workflow.read_policy(value)
    state.guard_excluded_paths(preview_dir, policies, scope=True, pinned=bool(policies))
    with state.open_directory(preview_dir, create=True) as directory:
        temporary = ".archive-index-" + secrets.token_hex(16) + ".tmp"
        fd = os.open(temporary, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        try:
            try:
                os.unlink(temporary, dir_fd=directory)
            except BaseException:
                os.close(fd)
                raise
            with os.fdopen(fd, "w+b") as output:
                try:
                    with state.capture_open(path) as original:
                        encoding = markdown_encoding(original.read(4))
                        original.seek(0)
                        reader = io.TextIOWrapper(original, encoding=encoding, newline="")
                        writer = io.TextIOWrapper(output, encoding=encoding, newline="", write_through=False)
                        mentioned = [False]
                        transform, matches = links.retarget_transform(str(path), str(source), str(destination))
                        try:
                            first = reader.read(1)
                            if first == "\ufeff":
                                writer.write(first)
                                first = ""

                            def lines():
                                prefix = first
                                while True:
                                    check_deadline(deadline)
                                    line = prefix + reader.readline(_MAX_LINE_CHARS + 1)
                                    prefix = ""
                                    if not line:
                                        break
                                    if len(line) > _MAX_LINE_CHARS:
                                        raise ValueError("Markdown line needs a streamed long-line parser")
                                    if "\0" in line:
                                        raise ValueError("Markdown contains NUL characters or has an unknown encoding")
                                    if state.spelling_key(source.name) in state.spelling_key(unquote(html.unescape(line))):
                                        mentioned[0] = True
                                    yield line

                            for line in links.rewrite_lines(lines(), transform):
                                writer.write(line)
                            writer.flush()
                        finally:
                            writer.detach()
                            reader.detach()
                except (ValueError, UnicodeError) as error:
                    if str(error) in {"Source or metadata changed while opening a file",
                                      "Archive referring document changed while reading"}:
                        raise
                    return {"path": str(path), "before_sha256": item["before_sha256"], "unresolved": str(error)}
                workflow.require(pinned_sha(path, state=state, deadline=deadline) == item["before_sha256"],
                                 "Archive referring document changed while streaming")
                if not matches[0]:
                    if mentioned[0]:
                        return {"path": str(path), "before_sha256": item["before_sha256"],
                                "unresolved": "Potential plan mention needs semantic inspection"}
                    return None
                output.seek(0)
                hashed = hashlib.sha256()
                while True:
                    check_deadline(deadline)
                    chunk = output.read(65536)
                    if not chunk:
                        break
                    hashed.update(chunk)
                digest = hashed.hexdigest()
                output.seek(0)
                key = hashlib.sha256((str(path) + "\0" + item["before_sha256"] + "\0" + digest).encode("utf-8")).hexdigest()
                preview = preview_dir / (key + ".md")
                workflow.guard_path(preview, value)
                if not workflow.guarded_exists(preview, value):
                    def copy(handle):
                        while True:
                            check_deadline(deadline)
                            chunk = output.read(65536)
                            if not chunk:
                                break
                            handle.write(chunk)
                    try:
                        state.publish_once(preview, copy, pinned=True, sync=True, mode=0o600)
                    except FileExistsError:
                        pass
                workflow.require(pinned_sha(preview, state=state, deadline=deadline) == digest,
                                 "Archive index preview differs")
                return {"path": str(path), "before_sha256": item["before_sha256"], "preview_path": str(preview),
                        "preview_sha256": digest, "encoding": encoding, "links": matches[0]}
        finally:
            try:
                os.unlink(temporary, dir_fd=directory)
            except FileNotFoundError:
                pass


def stage_baseline(path, digest, root, value, *, workflow, deadline):
    """Preserve exactly the document version inspected by the future checker."""
    state = workflow.state
    workflow.require(isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest)
                     and Path(path).is_absolute() and Path(root).is_absolute(), "Invalid archive index baseline")
    baseline = root / "archive/index-baselines" / (digest + ".bin")
    workflow.guard_path(baseline, value)
    if not workflow.guarded_exists(baseline, value):
        def copy(target):
            observed = hashlib.sha256()
            with state.capture_open(Path(path)) as source:
                before = os.fstat(source.fileno())
                while True:
                    check_deadline(deadline)
                    chunk = source.read(65536)
                    if not chunk:
                        break
                    observed.update(chunk)
                    target.write(chunk)
                after = os.fstat(source.fileno())
            state.require((before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                          == (after.st_size, after.st_mtime_ns, after.st_ctime_ns),
                          "Archive referring document changed while reading")
            state.require(observed.hexdigest() == digest, "Archive referring document changed while reading")
        try:
            state.publish_once(baseline, copy, pinned=True, sync=True, mode=0o600)
        except FileExistsError:
            pass
    workflow.require(pinned_sha(baseline, state=state, deadline=deadline) == digest
                     and pinned_sha(path, state=state, deadline=deadline) == digest,
                     "Archive referring document changed during scan")
    return str(baseline)


def stage(project, contract, value, preparation_path, *, workflow, journal):
    """Snapshot discovered index candidates; selection and publication remain separate."""
    transient = {"Source or metadata changed while opening a file", "Archive referring document changed while reading",
                 "Archive referring document changed while streaming", "Archive referring document changed during scan",
                 "Archive referring document changed during inventory"}
    for attempt in range(4):
        try:
            return _stage(project, contract, value, preparation_path, workflow=workflow, journal=journal)
        except OSError as error:
            if attempt == 3 or error.errno not in {errno.ENOENT, errno.ENOTDIR, errno.ELOOP}:
                raise
        except ValueError as error:
            if attempt == 3 or str(error) not in transient:
                raise
    raise ValueError("Archive index scan retry selection failed")


def _stage(project, contract, value, preparation_path, *, workflow, journal):
    contract, preparation_path = Path(contract), Path(preparation_path)
    root = contract.parent
    workflow.require(preparation_path.parent == root / "archive"
                     and (preparation_path.name == "preparation.json"
                          or re.fullmatch(r"preparation-[0-9a-f]{64}\.json", preparation_path.name)),
                     "Invalid archive preparation path")
    workflow.guard_path(preparation_path, value)
    preparation_bytes = workflow.state.capture_bytes(preparation_path)
    prepared = json.loads(preparation_bytes)
    preparation_hash = hashlib.sha256(preparation_bytes).hexdigest()
    if preparation_path.name != "preparation.json":
        workflow.require(preparation_path.name == "preparation-" + workflow.state.digest(prepared) + ".json",
                         "Archive preparation name does not bind its content")
    fields = {"schema_version", "run_id", "contract_path", "contract_sha256", "source_path", "source_sha256",
              "destination_path", "preview_path", "preview_sha256", "certificate_path", "certificate_sha256",
              "coverage_path", "coverage_sha256"}
    workflow.require(isinstance(prepared, dict) and set(prepared) in (fields, fields | {"renderer"}, fields | {"renderer", "renderer_sha256"})
                     and ("renderer" not in prepared or prepared["renderer"] == "markdown-v1")
                     and ("renderer_sha256" not in prepared or isinstance(prepared["renderer_sha256"], str)
                          and re.fullmatch(r"[0-9a-f]{64}", prepared["renderer_sha256"]))
                     and prepared.get("schema_version") == 1
                     and prepared.get("run_id") == value["run_id"] and prepared.get("contract_path") == str(contract)
                     and prepared.get("source_path") == value["plan_path"]
                     and prepared.get("source_sha256") == value["plan_sha256"]
                     and prepared.get("preview_path") in {str(root / "archive/plan-preview.md"),
                         str(root / "archive" / ("plan-preview-" + str(prepared.get("preview_sha256")) + ".md"))}
                     and prepared.get("certificate_path") == str(root / "completion.json"), "Invalid archive preparation")
    source, destination = Path(prepared["source_path"]), Path(prepared["destination_path"])
    plans = Path(project) / "plans"
    workflow.require(source.is_relative_to(plans) and not source.is_relative_to(plans / "done")
                     and destination == plans / "done" / source.relative_to(plans)
                     and Path(prepared["coverage_path"]).parent == root / "archive"
                     and Path(prepared["coverage_path"]).name.startswith("auto-archive-check-"),
                     "Archive preparation paths do not match the approved plan")
    input_seals = {prepared["contract_path"]: prepared["contract_sha256"],
                   prepared["source_path"]: prepared["source_sha256"],
                   prepared["preview_path"]: prepared["preview_sha256"],
                   prepared["coverage_path"]: prepared["coverage_sha256"],
                   prepared["certificate_path"]: prepared["certificate_sha256"]}
    workflow.require(pinned_sha(preparation_path, state=workflow.state) == preparation_hash,
                     "Archive preparation changed during validation")
    deadline = journal.autonomous_deadline(str(contract))
    def check_inputs():
        for path, digest in input_seals.items():
            workflow.guard_path(path, value)
            workflow.require(pinned_sha(path, state=workflow.state, deadline=deadline) == digest, "Archive input changed")
    check_inputs()
    discovered = discover(project, value, source, destination, workflow=workflow, deadline=deadline)
    rows = []
    for item in discovered:
        path = item["path"]
        workflow.require(pinned_sha(path, state=workflow.state, deadline=deadline) == item["before_sha256"],
                         "Archive referring document changed during scan")
        if item.get("streamed"):
            row = stage_streamed(item, source, destination, root, value, workflow=workflow, deadline=deadline)
            if row is not None:
                row["baseline_path"] = stage_baseline(path, item["before_sha256"], root, value,
                                                      workflow=workflow, deadline=deadline)
                row["baseline_sha256"] = item["before_sha256"]
                rows.append(row)
            continue
        if "unresolved" in item:
            rows.append({**item, "baseline_path": stage_baseline(path, item["before_sha256"], root, value,
                                                                 workflow=workflow, deadline=deadline),
                         "baseline_sha256": item["before_sha256"]})
            continue
        content = item["after"].encode(item["encoding"])
        digest = hashlib.sha256(content).hexdigest()
        key = hashlib.sha256((path + "\0" + item["before_sha256"] + "\0" + digest).encode("utf-8")).hexdigest()
        preview = root / "archive/index-previews" / (key + ".md")
        workflow.guard_path(preview, value)
        if not workflow.guarded_exists(preview, value):
            try:
                workflow.state.publish_once(preview, lambda handle: handle.write(content), pinned=True, sync=True, mode=0o600)
            except FileExistsError:
                pass
        workflow.require(pinned_sha(preview, state=workflow.state, deadline=deadline) == digest, "Archive index preview differs")
        rows.append({"path": path, "before_sha256": item["before_sha256"],
                     "baseline_path": stage_baseline(path, item["before_sha256"], root, value,
                                                     workflow=workflow, deadline=deadline),
                     "baseline_sha256": item["before_sha256"], "preview_path": str(preview),
                     "preview_sha256": digest, "encoding": item["encoding"], "links": item["links"]})
    check_inputs()
    workflow.require(pinned_sha(preparation_path, state=workflow.state, deadline=deadline) == preparation_hash
                     and not workflow.guarded_exists(destination, value),
                     "Archive inputs changed during index inventory")
    record = {"schema_version": 1, "run_id": value["run_id"], "preparation_path": str(preparation_path),
              "preparation_sha256": preparation_hash, "documents": rows}
    manifest = root / "archive" / ("indexes-" + workflow.state.digest(record) + ".json")
    workflow.guard_path(manifest, value)
    try:
        journal.publish(manifest, record, policy_contract=str(contract))
    except FileExistsError:
        existing, _ = journal.read(manifest)
        workflow.require(existing == record, "Archive index inventory differs")
    workflow.require(pinned_sha(preparation_path, state=workflow.state, deadline=deadline) == preparation_hash,
                     "Archive preparation changed during index inventory")
    check_inputs()
    workflow.require(not workflow.guarded_exists(destination, value), "Archive destination appeared during index inventory")
    for row in rows:
        workflow.require(pinned_sha(row["path"], state=workflow.state, deadline=deadline) == row["before_sha256"],
                         "Archive referring document changed during inventory")
        workflow.require(pinned_sha(row["baseline_path"], state=workflow.state, deadline=deadline) == row["baseline_sha256"],
                         "Archive index baseline changed during inventory")
        if "preview_path" in row:
            workflow.require(pinned_sha(row["preview_path"], state=workflow.state, deadline=deadline) == row["preview_sha256"],
                             "Archive index preview changed during inventory")
    return {"indexes_path": str(manifest), "index_candidates": len(rows),
            "unresolved_indexes": [row["path"] for row in rows if "unresolved" in row]}
