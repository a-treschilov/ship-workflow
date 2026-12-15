"""Validate evidence execution records and bound check-input references."""

from pathlib import Path


def declared_checks(value, repo, is_autonomous_prerequisite):
    return [check for group in ("preflight_checks", "pre_review_checks", "required_gates")
            for check in value.get(group, {}).get(repo, [])] + [
                item for item in value.get("prerequisites", [])
                if item.get("repo") == repo and is_autonomous_prerequisite(item)]


def execution_references(artifacts, inputs, delivery, local_inputs=None):
    fields = {}
    if inputs is not None:
        fields["input_bindings"] = inputs
    if local_inputs is not None:
        fields["local_input_binding"] = local_inputs
    if delivery is not None:
        artifacts.append(delivery["path"])
        fields["deliverable_binding"] = delivery
    return fields


class EvidenceBindings:
    """Verify execution and input bindings through guarded artifact operations."""

    def __init__(self, state, artifacts, inputs, check_command, bound, guarded_sha, guarded_load,
                 is_autonomous_prerequisite):
        self.state = state
        self.artifacts = artifacts
        self.inputs = inputs
        self.check_command = check_command
        self.bound = bound
        self.guarded_sha = guarded_sha
        self.guarded_load = guarded_load
        self.is_autonomous_prerequisite = is_autonomous_prerequisite

    def checked_reference(self, value, reference):
        self.state.require(
            isinstance(reference, dict) and set(reference) == {"path", "sha256"}, "Invalid artifact binding"
        )
        path = self.artifacts.checked_local_artifact(value, reference["path"])
        self.state.require(
            reference == {"path": str(path), "sha256": self.guarded_sha(path, value)},
            "Bound artifact hash changed",
        )
        return path

    def validate_input_binding(self, value, repo, record, *, historical=False):
        self.validate_local_input_binding(value, repo, record, historical=historical)
        checks = {
            check["id"]: check
            for check in declared_checks(value, repo, self.is_autonomous_prerequisite)
            if check.get("external_input_stores")
        }
        claimed = {claim["id"] for claim in record["claims"]}.intersection(checks)
        binding = record.get("input_bindings")
        if binding is None and not claimed:
            return
        self.state.require(
            isinstance(binding, dict) and set(binding) == {"before", "after"},
            "External check needs input bindings before and after execution",
        )
        static_inspection = (record.get("kind") == "static" and record.get("producer") == "checker"
                             and record.get("static_check_phase_id"))
        if static_inspection:
            self.state.require(len(claimed) == 1, "Static STORE observation needs one declared check")
            check_id = next(iter(claimed))
            self.state.require(checks[check_id].get("kind") == "static", "Static STORE check has the wrong kind")
        else:
            execution_path = self.artifacts.checked_local_artifact(value, record.get("execution_record"))
            self.state.require(
                str(execution_path) in record["artifact_paths"], "External input execution record must be sealed"
            )
            execution = self.guarded_load(execution_path, value)
            check_id = execution.get("check_id")
        self.state.require(
            check_id in checks and claimed <= {check_id}, "Evidence has the wrong external input check"
        )
        check = checks[check_id]
        if not static_inspection:
            self.state.require(
                record.get("command") == self.check_command(check), "Wrong command for external check inputs"
            )
        by_boundary = {}
        for boundary, reference in binding.items():
            path = self.checked_reference(value, reference)
            self.state.require(
                str(path) in record["artifact_paths"], "External input manifest must be sealed"
            )
            observation = self.guarded_load(path, value)
            self.bound(value, repo, observation)
            self.state.require(
                observation.get("check_id") == check_id and observation.get("boundary") == boundary,
                "Wrong external input check or observation boundary",
            )
            by_boundary[boundary] = observation.get("inputs")
        rows = by_boundary["before"]
        self.state.require(
            isinstance(rows, list) and rows == by_boundary["after"], "External input observations differ"
        )
        self.state.require(
            all(isinstance(row, dict) for row in rows)
            and [(row.get("path"), row.get("store")) for row in rows]
            == sorted(check["external_input_stores"].items()),
            "Missing or unexpected external check inputs",
        )
        if not historical:
            persistent = [{**row, "directories": [entry[:2] for entry in row["directories"]]} for row in rows]
            self.state.require(
                persistent == self.inputs.external_input_rows(value, check, command_input=False),
                "External check input is stale",
            )
        local = [path for path in check["input_paths"] if path not in check["external_input_stores"]]
        if local:
            registry_path = str(Path(binding["before"]["path"]).with_name("manifest.json"))
            registry = self.artifacts.checked_local_artifact(value, registry_path)
            self.state.require(
                str(registry) in record["artifact_paths"], "Local input registry must be sealed"
            )
            snapshots = self.guarded_load(registry, value)
            self.state.require(
                [row["path"] for row in snapshots] == local, "Missing or unexpected local check inputs"
            )
            for row in snapshots:
                path = self.artifacts.checked_local_artifact(value, row["snapshot"])
                self.state.require(
                    str(path) in record["artifact_paths"] and self.guarded_sha(path, value) == row["sha256"],
                    "Local input snapshot must match its seal",
                )
            if not historical:
                self.inputs.check_inputs_unchanged([registry], value)

    def validate_local_input_binding(self, value, repo, record, *, historical=False):
        checks = {check["id"]: check for check in declared_checks(value, repo, self.is_autonomous_prerequisite)
                  if any(path not in check.get("external_input_stores", {}) for path in check.get("input_paths", []))}
        claimed = {claim["id"] for claim in record["claims"]}.intersection(checks)
        binding = record.get("local_input_binding")
        required = value.get("telemetry_policy", {}).get("local_input_binding_required") is True
        if binding is None and (not required or not claimed):
            return
        self.state.require(len(claimed) == 1, "Local input binding needs one declared check")
        identifier = next(iter(claimed))
        check = checks[identifier]
        registry = self.checked_reference(value, binding)
        self.state.require(str(registry) in record.get("artifact_paths", []), "Local input registry must be sealed")
        static_inspection = (check.get("kind") == "static" and record.get("kind") == "static"
                             and record.get("producer") == "checker" and record.get("static_check_phase_id"))
        if not static_inspection:
            execution = self.guarded_load(self.artifacts.checked_local_artifact(value, record.get("execution_record")), value)
            self.state.require(execution.get("check_id") == identifier and record.get("command") == self.check_command(check),
                               "Local input binding has the wrong check")
        rows = self.guarded_load(registry, value)
        local = [path for path in check["input_paths"] if path not in check.get("external_input_stores", {})]
        self.state.require(isinstance(rows, list) and all(isinstance(row, dict) and set(row) == {"path", "snapshot", "sha256"}
                                                         for row in rows)
                           and [row["path"] for row in rows] == local, "Missing or unexpected local check inputs")
        for row in rows:
            snapshot = self.artifacts.checked_local_artifact(value, row["snapshot"])
            self.state.require(str(snapshot) in record["artifact_paths"] and self.guarded_sha(snapshot, value) == row["sha256"],
                               "Local input snapshot must match its seal")
        if not historical:
            self.inputs.check_inputs_unchanged([str(registry)], value)

    def match_delivery_reference(self, record, expected):
        self.state.require(
            record.get("deliverable_binding") == expected,
            "Proof does not bind the current deliverable manifest",
        )

    def execution_binding(self, record, value=None):
        if not record.get("execution_record"):
            return
        execution_path = str(self.artifacts.absolute_file(record["execution_record"], value))
        self.state.require(
            execution_path in record.get("artifact_paths", []), "Execution record must be sealed"
        )
        execution = (
            self.guarded_load(execution_path, value) if value is not None else self.state.load(execution_path)
        )
        for field in ("producer", "command", "exit_code"):
            self.state.require(
                execution.get(field) == record.get(field), "Execution record differs: " + field
            )
        if "input_bindings" in execution or "input_bindings" in record:
            self.state.require(
                execution.get("input_bindings") == record.get("input_bindings"),
                "Execution input bindings differ",
            )
        if "local_input_binding" in execution or "local_input_binding" in record:
            self.state.require(execution.get("local_input_binding") == record.get("local_input_binding"),
                               "Execution local input binding differs")
        if "deliverable_binding" in execution or "deliverable_binding" in record:
            self.match_delivery_reference(record, execution.get("deliverable_binding"))
        self.state.require(
            execution.get("log") in record.get("artifact_paths", []), "Execution log must be sealed"
        )
