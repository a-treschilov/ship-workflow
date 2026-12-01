"""Capture and validate declared check inputs at execution boundaries."""

import hashlib
import os
from pathlib import Path


class CheckInputs:
    """Use guarded artifacts and STORE bindings for check input observations."""

    def __init__(self, state, artifacts, store_bindings, store, version):
        self.state = state
        self.artifacts = artifacts
        self.store_bindings = store_bindings
        self.store = store
        self.version = version

    def snapshot_inputs(self, paths, out_dir, repo_root, read_excludes, *, value=None, pinned_out_dir=None):
        if not paths:
            return []
        output = Path(out_dir)
        policy = value or {"_read_policy": ((repo_root, read_excludes),) if read_excludes else ()}
        physical_output = (
            Path(pinned_out_dir)
            if pinned_out_dir is not None
            else self.artifacts.guarded_resolve(output.absolute(), policy)
        )
        try:
            with self.state.open_directory(physical_output):
                raise ValueError("Input snapshot directory already exists")
        except FileNotFoundError:
            pass
        payload = []
        for item in paths:
            source = self.artifacts.local_snapshot_source(item, policy)
            read = (
                self.state.capture_bytes if self.artifacts.snapshot_reads_pinned(policy) else Path.read_bytes
            )
            data = read(source)
            self.state.require(data == read(source), "Check input changed while snapshotting")
            payload.append((str(Path(item)), data))
        rows = []
        with self.state.open_directory(physical_output, create=True) as directory:
            for index, (source, data) in enumerate(payload):
                target = output / f"{index}.input"
                fd = os.open(
                    target.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o666, dir_fd=directory
                )
                with os.fdopen(fd, "wb") as handle:
                    handle.write(data)
                rows.append(
                    {"path": source, "snapshot": str(target), "sha256": hashlib.sha256(data).hexdigest()}
                )
        registry = output / "manifest.json"
        self.state.write_once(physical_output / "manifest.json", rows, pinned=True)
        return [str(registry), *[row["snapshot"] for row in rows]]

    def check_inputs_unchanged(self, paths, value=None):
        if not paths:
            return
        for row in (
            self.artifacts.guarded_load(paths[0], value) if value is not None else self.state.load(paths[0])
        ):
            self.state.require(
                self.artifacts.local_digest(row["path"], value or {}) == row["sha256"],
                "Check input changed during execution",
            )

    def external_input_rows(self, value, check, *, command_input):
        guard = self.store_bindings.excluded_guard(value)
        return [
            {
                "path": path,
                "store": name,
                **self.store.observe(
                    path,
                    self.store_bindings.store_file(value, path, name),
                    guard,
                    command_input=command_input,
                ),
            }
            for path, name in sorted(check.get("external_input_stores", {}).items())
        ]

    def before_check_inputs(self, value, repo, check, out_dir, *, pinned_out_dir=None):
        external = check.get("external_input_stores", {})
        if external:
            out_dir = self.artifacts.run_local_path(value, str(out_dir))
            out_dir = self.artifacts.canonical_run_artifact(value, out_dir)
        paths = self.snapshot_inputs(
            [path for path in check.get("input_paths", []) if path not in external],
            out_dir,
            value["repo_paths"][repo],
            self.artifacts.repo_read_excludes(value, repo),
            value=value,
            pinned_out_dir=pinned_out_dir,
        )
        if not external:
            return paths, None
        before = {
            "schema_version": self.version,
            "run_id": value["run_id"],
            "repo": repo,
            "check_id": check["id"],
            "boundary": "before",
            "inputs": self.external_input_rows(value, check, command_input=True),
        }
        path = Path(out_dir) / "external-before.json"
        destination = Path(pinned_out_dir) / path.name if pinned_out_dir is not None else path
        self.state.write_once(destination, before, pinned=True)
        return paths, ({"path": str(path), "sha256": self.artifacts.guarded_sha(path, value)}, before)

    def after_check_inputs(self, value, check, paths, observation):
        self.check_inputs_unchanged(paths, value)
        if observation is None:
            return paths, None
        reference, before = observation
        self.state.require(
            reference
            == {"path": reference["path"], "sha256": self.artifacts.guarded_sha(reference["path"], value)},
            "External input observation changed",
        )
        rows = self.external_input_rows(value, check, command_input=True)
        after = Path(reference["path"]).with_name("external-after.json")
        self.state.write_once(after, {**before, "boundary": "after", "inputs": rows}, pinned=True)
        self.state.require(rows == before["inputs"], "External check input changed during execution")
        return [*paths, reference["path"], str(after)], {
            "before": reference,
            "after": {"path": str(after), "sha256": self.artifacts.guarded_sha(after, value)},
        }
