"""Select, snapshot and validate staged and repository deliverables."""

import hashlib
import os
from pathlib import Path


def delivery_scope(entry):
    return entry.get("required_at")


def staged_deliverables(value, repo):
    return any("required_at" in entry for entry in value.get("deliverables", {}).get(repo, []))


def deliverable_selection(value, repo, slice_item=None, criterion_ids=None, *, require):
    require(repo in value["repos"], "Unknown deliverable repo")
    entries = value.get("deliverables", {}).get(repo, [])
    if slice_item is None and criterion_ids is None:
        return entries, []
    require(
        slice_item is not None or not staged_deliverables(value, repo),
        "Staged deliverables need an approved slice",
    )
    criteria = (
        {entry["criterion_id"] for entry in slice_item["contributions"]}
        if slice_item is not None
        else set(criterion_ids)
    )
    selected, pending = [], []
    for entry in entries:
        scope = delivery_scope(entry)
        due = (
            scope == {"scope": "slice", "slice_id": slice_item["id"]}
            if scope
            else bool(criteria.intersection(entry["criterion_ids"]))
        )
        if due:
            selected.append(entry)
        else:
            pending.append(entry["id"])
    return selected, pending


def deliverable_scope_record(slice_item):
    return {"scope": "repo"} if slice_item is None else {"scope": "slice", "slice_id": slice_item["id"]}


class Deliverables:
    """Use guarded artifacts and STORE bindings to snapshot and verify deliverables."""

    def __init__(
        self, state, artifacts, store_bindings, store, version, bound, unique_ids, artifact_reference
    ):
        self.state = state
        self.artifacts = artifacts
        self.store_bindings = store_bindings
        self.store = store
        self.version = version
        self.bound = bound
        self.unique_ids = unique_ids
        self.artifact_reference = artifact_reference

    def deliverable_selection(self, value, repo, slice_item=None, criterion_ids=None):
        return deliverable_selection(value, repo, slice_item, criterion_ids, require=self.state.require)

    def snapshot_deliverables(self, value, repo, out_dir, criterion_ids=None, *, slice_item=None):
        entries, pending = self.deliverable_selection(value, repo, slice_item, criterion_ids)
        staged = staged_deliverables(value, repo)
        self.state.require(entries or (staged and pending), "No deliverables declared")
        output = self.artifacts.run_local_path(value, out_dir)
        if staged:
            output = self.artifacts.canonical_run_artifact(value, output)
        self.state.require(not output.exists(), "Snapshot directory already exists")
        payload = []
        for entry in entries:
            row = {"id": entry["id"], "path": entry["path"]}
            if "store" in entry:
                name = entry["store"]
                declaration = self.store_bindings.store_file(value, entry["path"], name)
                observation = self.store.observe(
                    entry["path"], declaration, self.store_bindings.excluded_guard(value)
                )
                row.update(store=name, **observation)
                payload.append((row, None))
            else:
                source = self.artifacts.local_snapshot_source(entry["path"], value)
                read = (
                    self.state.capture_bytes
                    if self.artifacts.snapshot_reads_pinned(value)
                    else Path.read_bytes
                )
                data = read(source)
                self.state.require(data == read(source), "Deliverable changed while snapshotting")
                row["sha256"] = hashlib.sha256(data).hexdigest()
                payload.append((row, data))
        if staged:
            with self.state.open_directory(output.parent, create=True) as parent:
                os.mkdir(output.name, dir_fd=parent)
        else:
            output.mkdir(parents=True)
        rows = []
        for index, (row, data) in enumerate(payload):
            if data is not None:
                snapshot = output / f"{index}.snapshot"
                if staged:
                    with self.state.open_directory(output) as parent:
                        fd = os.open(
                            snapshot.name,
                            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                            0o666,
                            dir_fd=parent,
                        )
                    with os.fdopen(fd, "wb") as handle:
                        handle.write(data)
                else:
                    with snapshot.open("xb") as handle:
                        handle.write(data)
                row["snapshot"] = str(snapshot)
            rows.append(row)
        result = {
            "schema_version": self.version,
            "run_id": value["run_id"],
            "repo": repo,
            "deliverables": rows,
        }
        if staged:
            result.update(scope=deliverable_scope_record(slice_item), pending=pending)
        self.state.write_once(output / "manifest.json", result, pinned=staged)
        return str(output / "manifest.json")

    def read_deliverable_manifest(self, value, repo, path, *, slice_item=None, criterion_ids=None):
        entries, pending = self.deliverable_selection(value, repo, slice_item, criterion_ids)
        staged = staged_deliverables(value, repo)
        if not entries and (not path or not staged):
            return None, []
        self.state.require(
            path, "Missing required deliverable manifest for " + ", ".join(entry["id"] for entry in entries)
        )
        manifest_path = (
            self.artifacts.checked_local_artifact(value, path)
            if staged
            else self.artifacts.run_local_path(value, path, file=True)
        )
        record = self.artifacts.guarded_load(manifest_path, value)
        self.bound(value, repo, record)
        if staged:
            self.state.require(
                record.get("scope") == deliverable_scope_record(slice_item)
                and record.get("pending") == pending,
                "Wrong deliverable scope or pending IDs",
            )
        rows = record.get("deliverables")
        self.unique_ids(rows, "deliverable manifest")
        indexed = {row["id"]: row for row in rows}
        self.state.require(
            set(indexed) == {e["id"] for e in entries}, "Incomplete deliverable manifest or wrong IDs"
        )
        return manifest_path, [(entry, indexed[entry["id"]]) for entry in entries]

    def validate_deliverable_row(self, value, entry, row, *, historical=False):
        self.state.require(row.get("path") == entry["path"], "Wrong deliverable path")
        if "store" in entry:
            name = entry["store"]
            self.state.require(
                row.get("store") == name and "snapshot" not in row, "Wrong STORE deliverable mode"
            )
            if not historical:
                declaration = self.store_bindings.store_file(value, entry["path"], name)
                actual = self.store.observe(
                    entry["path"], declaration, self.store_bindings.excluded_guard(value)
                )
                self.state.require(
                    row == {"id": entry["id"], "path": entry["path"], "store": name, **actual},
                    f"Published deliverable differs from snapshot: {entry['id']}",
                )
            return []
        self.state.require("store" not in row, "Wrong local deliverable mode")
        snapshot = self.artifacts.run_local_path(value, row.get("snapshot"), file=True)
        self.state.require(self.artifacts.guarded_sha(snapshot, value) == row.get("sha256"), "Deliverable snapshot changed")
        if not historical:
            self.state.require(
                self.artifacts.local_digest(entry["path"], value) == row["sha256"],
                "Published deliverable differs from snapshot",
            )
        return [str(snapshot)]

    def validate_deliverables(
        self, value, repo, path, criterion_ids=None, *, slice_item=None, historical=False
    ):
        manifest_path, rows = self.read_deliverable_manifest(
            value, repo, path, slice_item=slice_item, criterion_ids=criterion_ids
        )
        if manifest_path is None:
            return []
        sealed = [str(manifest_path)]
        for entry, row in rows:
            sealed += self.validate_deliverable_row(value, entry, row, historical=historical)
        return sealed

    def deliverable_binding(self, value, repo, path, *, slice_item=None):
        paths = self.validate_deliverables(value, repo, path, slice_item=slice_item)
        selected, _ = self.deliverable_selection(value, repo, slice_item)
        reference = (
            self.artifact_reference(paths[0], value) if selected and staged_deliverables(value, repo) else None
        )
        return reference, paths
