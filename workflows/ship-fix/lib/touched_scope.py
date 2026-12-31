"""Track prepared paths and confirmed changes for a mutable touched scope."""

import json
import os
from pathlib import Path
import secrets


def journal_path(scope):
    scope = Path(scope)
    return scope.parent / ("." + scope.name + ".ship-touched")


def binding_path(scope):
    scope = Path(scope)
    return scope.parent / ("." + scope.name + ".ship-touched-binding.json")


def load_json(state, path, policies):
    path = state.guard_excluded_paths(Path(path).absolute(), policies, pinned=bool(policies))
    return json.loads(state.capture_bytes(path))


def create(state, scope, repo, root, baseline, policies):
    directory = journal_path(scope)
    state.guard_excluded_paths(directory, policies, pinned=True)
    metadata = directory / "scope.json"
    if not state.guarded_exists(metadata, policies):
        state.require(not state.guarded_exists(binding_path(scope), policies), "Touched journal is missing")
        initial = state.scope_paths(scope, pinned=True)
        state.write_once(metadata, {"scope": str(scope), "repo": repo, "root": str(root),
                                    "baseline": str(baseline), "initial": initial}, pinned=True)
    binding = binding_path(scope)
    if not state.guarded_exists(binding, policies):
        state.write_once(binding, {"scope": str(scope), "journal": str(directory)}, pinned=True)
    return read(state, scope, repo, root, baseline, policies)


def read(state, scope, repo, root, baseline, policies):
    directory = journal_path(scope)
    state.guard_excluded_paths(directory, policies, pinned=True)
    metadata_path = directory / "scope.json"
    if not state.guarded_exists(metadata_path, policies):
        state.require(not state.guarded_exists(binding_path(scope), policies), "Touched journal is missing")
        return None
    binding = binding_path(scope)
    state.require(state.guarded_exists(binding, policies)
                  and load_json(state, binding, policies) == {"scope": str(scope), "journal": str(directory)},
                  "Touched journal binding is missing or changed")
    metadata = load_json(state, metadata_path, policies)
    state.require(isinstance(metadata, dict), "Invalid touched journal")
    state.require(metadata.get("scope") == str(scope) and metadata.get("repo") == repo
                  and metadata.get("root") == str(root) and metadata.get("baseline") == str(baseline),
                  "Touched journal belongs to another task")
    initial = metadata.get("initial")
    state.require(isinstance(initial, list), "Invalid touched journal")
    initial = [state.relative_path(path) for path in initial]
    result = {"directory": directory, "initial": set(initial), "prepared": {}, "confirmed": set()}
    for kind in ("prepared", "confirmed"):
        folder = directory / kind
        try:
            with state.open_directory(folder) as descriptor:
                entries = sorted(os.listdir(descriptor))
        except FileNotFoundError:
            continue
        for name in entries:
            state.require(name.endswith(".json"), "Invalid touched journal entry")
            record = load_json(state, folder / name, policies)
            state.require(isinstance(record, dict), "Invalid touched journal entry")
            path = state.relative_path(record.get("path"))
            state.require(name == state.digest(path) + ".json", "Invalid touched journal entry")
            if kind == "prepared":
                state.require(set(record) in ({"path", "baseline"}, {"path", "baseline", "adoption_path"})
                              and isinstance(record["baseline"], dict),
                              "Invalid prepared path record")
                if "adoption_path" in record:
                    adoption = Path(record["adoption_path"])
                    state.require(adoption.is_absolute() and adoption.is_relative_to(Path(scope).parent.parent)
                                  and adoption.name == state.digest(path) + ".json"
                                  and adoption.parent.name == "adoptions", "Invalid adoption record path")
                    entry = load_json(state, adoption, policies)
                    state.require(isinstance(entry, dict) and entry.get("path") == path
                                  and entry.get("baseline") == record["baseline"], "Adoption record is missing or changed")
                result[kind][path] = record
            else:
                state.require(set(record) == {"path"}, "Invalid confirmed path record")
                result[kind].add(path)
    state.require(result["confirmed"] <= result["prepared"].keys(), "Confirmation lacks preparation")
    return result


def write_record(state, journal, kind, path, record, policies, *, before_link=None):
    target = journal["directory"] / kind / (state.digest(path) + ".json")
    state.guard_excluded_paths(target, policies, pinned=True)
    if state.guarded_exists(target, policies):
        state.require(load_json(state, target, policies) == record, "Touched journal record changed")
    else:
        state.write_once(target, record, pinned=True, before_link=before_link)


def observations(state, journal, root, baseline, policies):
    changed = set()
    guard = lambda item: state.guard_excluded_paths(Path(item).absolute(), policies, pinned=bool(policies))
    for path, prepared in journal["prepared"].items():
        record = state.baseline_record(root, baseline, path, guard=guard, pinned=True)
        state.require(record is not None and record == prepared.get("baseline"),
                      "First-touch baseline record changed")
        original = state.file_state(state.safe_path(baseline, record["path"], guard=guard), pinned=True)
        state.require(original == record["state"], "First-touch baseline was modified")
        current = state.file_state(state.safe_path(root, path, guard=guard), pinned=True)
        if current != record["state"]:
            changed.add(path)
    return changed


def repository_journals(state, directory, repo, root, baseline, policies):
    directory = state.guard_excluded_paths(Path(directory).absolute(), policies, pinned=True)
    try:
        with state.open_directory(directory) as descriptor:
            entries = sorted(name for name in os.listdir(descriptor) if name.startswith("repo-"))
    except FileNotFoundError:
        return []
    result = []
    for name in entries:
        binding = load_json(state, directory / name, policies)
        state.require(isinstance(binding, dict) and isinstance(binding.get("scope_file"), str)
                      and name == "repo-" + state.digest(binding["scope_file"]) + ".json"
                      and binding.get("root") == str(root) and binding.get("baseline") == str(baseline)
                      and isinstance(binding.get("touched"), str), "Invalid repository touched journal binding")
        scope = Path(binding["touched"])
        state.require(scope.is_absolute(), "Invalid repository touched journal path")
        journal = read(state, scope, repo, root, baseline, policies)
        state.require(journal is not None, "Missing repository touched journal")
        result.append((scope, journal))
    return result


def publish(state, scope, paths, *, before_replace=None):
    scope = Path(scope)
    with state.open_directory(scope.parent) as directory:
        name = ".ship-touched-" + secrets.token_hex(16)
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o666, dir_fd=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(sorted(paths), handle, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            if before_replace is not None:
                before_replace()
            os.replace(name, scope.name, src_dir_fd=directory, dst_dir_fd=directory)
            os.fsync(directory)
        finally:
            try:
                os.unlink(name, dir_fd=directory)
            except FileNotFoundError:
                pass
