"""Validate declared producer-to-consumer artifact handoffs."""

import os
import json
from pathlib import Path
import re


FIELDS = {"producer", "consumer", "deliverable_id", "producer_gate_id", "consumer_gate_id",
          "consumer_criterion_id", "consumer_paths"}


def supports_autonomous(value):
    """Whether the autonomous scheduler supports every declared form of repository coupling."""
    policy = value.get("telemetry_policy", {})
    def supported_criterion(criterion):
        participants = criterion.get("repos", [])
        if len(participants) == 1 and not criterion.get("assessment_repo"):
            return True
        owner = criterion.get("assessment_repo")
        producers = {entry.get("producer") for entry in value.get("repo_handoffs", [])
                     if entry.get("consumer") == owner}
        return (criterion.get("mandatory") is True and policy.get("cross_repo_checker_binding_required") is True and owner in participants
                and len(participants) > 1 and set(participants) - {owner} <= producers)
    criteria = {item.get("id"): item for item in value.get("criteria", []) if isinstance(item, dict)}
    contracts = value.get("cross_repo_contracts", [])
    supported_contracts = (isinstance(contracts, list) and all(
        isinstance(item, dict) and set(item) == {"criterion_id"} and item["criterion_id"] in criteria
        and len(criteria[item["criterion_id"]].get("repos", [])) > 1
        and supported_criterion(criteria[item["criterion_id"]]) for item in contracts))
    return (bool(value.get("repo_handoffs")) and value.get("initialize_all_repos") is True
            and policy.get("agent_handoff_binding_required") is True
            and policy.get("agent_implementation_required") is True
            and policy.get("agent_checker_required") is True
            and supported_contracts and not value.get("external_stores")
            and not value.get("from_review") and not value.get("slice_schedules")
            and all(supported_criterion(criterion) for criterion in value.get("criteria", [])))


def reference_marker(reference):
    if (not isinstance(reference, dict) or set(reference) != {"path", "sha256"}
            or not isinstance(reference.get("path"), str) or not Path(reference["path"]).is_absolute()
            or not isinstance(reference.get("sha256"), str) or not re.fullmatch(r"[0-9a-f]{64}", reference["sha256"])):
        raise ValueError("Invalid handoff reference")
    return "HANDOFF_BINDING_JSON=" + json.dumps(reference, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def validate(value, repos, *, state, read_policy, require):
    entries = value.get("repo_handoffs", [])
    require(isinstance(entries, list), "Repository handoffs must be a list")
    if not entries:
        return
    require(len(repos) > 1 and value.get("initialize_all_repos") is True,
            "Repository handoffs require early initialization of every repository")
    require(not value.get("independent_repos"), "Repository handoffs are not independent execution")
    require(value.get("telemetry_policy", {}).get("local_input_binding_required") is True,
            "Repository handoffs require bound local check inputs")
    policies = read_policy(value)
    roots = {}
    for repo in repos:
        root = state.guard_excluded_paths(Path(value["repo_paths"][repo]), policies, pinned=bool(policies))
        roots[repo] = root if policies else root.resolve()
    require(not any(left.is_relative_to(right) or right.is_relative_to(left)
                    for index, left in enumerate(roots.values()) for right in list(roots.values())[index + 1:]),
            "Repository handoff roots cannot overlap")
    seen = set()
    consumers = set()
    for entry in entries:
        require(isinstance(entry, dict) and set(entry) == FIELDS, "Invalid repository handoff")
        producer, consumer = entry.get("producer"), entry.get("consumer")
        require(producer in repos and consumer in repos and repos.index(producer) < repos.index(consumer),
                "Repository handoff producer must precede its consumer")
        for field in ("deliverable_id", "producer_gate_id", "consumer_gate_id", "consumer_criterion_id"):
            state.text(entry.get(field), "repository handoff " + field)
        identity = (producer, consumer, entry["deliverable_id"])
        require(identity not in seen, "Duplicate repository handoff")
        seen.add(identity)
        consumers.add(consumer)
        outputs = [item for item in value.get("deliverables", {}).get(producer, [])
                   if item.get("id") == entry["deliverable_id"]]
        require(len(outputs) == 1 and outputs[0].get("required_at") == {"scope": "repo"}
                and "store" not in outputs[0], "Repository handoff requires a local repo-stage deliverable")
        output = Path(outputs[0]["path"])
        guarded = state.guard_excluded_paths(output, policies, pinned=bool(policies))
        output = guarded if policies else guarded.parent.resolve() / guarded.name
        require(output.is_relative_to(roots[producer]) and output != roots[producer],
                "Repository handoff deliverable must be inside the producer")
        producer_gates = [item for item in value["required_gates"][producer]
                          if item.get("id") == entry["producer_gate_id"]]
        consumer_gates = [item for item in value["required_gates"][consumer]
                          if item.get("id") == entry["consumer_gate_id"]]
        require(len(producer_gates) == len(consumer_gates) == 1 and all(
            gate.get("kind") == "empirical" and isinstance(gate.get("argv"), list)
            for gate in (producer_gates[0], consumer_gates[0])), "Repository handoff needs executable required gates")
        criteria = [item for item in value["criteria"] if item.get("id") == entry["consumer_criterion_id"]]
        require(len(criteria) == 1 and criteria[0].get("mandatory") is True and criteria[0].get("kind") == "empirical"
                and criteria[0].get("repos") == [consumer], "Repository handoff needs a mandatory consumer criterion")
        paths = entry.get("consumer_paths")
        require(isinstance(paths, list) and paths, "Repository handoff needs consumer paths")
        normalized = [state.relative_path(path) for path in paths]
        require(len(normalized) == len(set(normalized)), "Duplicate repository handoff consumer path")
        inputs = consumer_gates[0].get("input_paths", [])
        external = consumer_gates[0].get("external_input_stores", {})
        required_inputs = [str(output), *(str(roots[consumer] / path) for path in normalized)]
        require(all(path in inputs and path not in external for path in required_inputs),
                "Consumer gate must bind the producer output and every synchronized consumer path")
    require(set(repos[1:]) <= consumers, "Every later repository requires a declared handoff")


def validate_scopes(value, descriptors, *, state, require):
    entries = value.get("repo_handoffs", [])
    require(isinstance(entries, list), "Repository handoffs must be a list")
    for entry in entries:
        require(isinstance(entry, dict) and set(entry) == FIELDS and entry.get("consumer") in descriptors
                and isinstance(entry.get("consumer_paths"), list), "Invalid repository handoff scope")
        scope = descriptors[entry["consumer"]]["source_scope"]
        exclusions = descriptors[entry["consumer"]]["excludes"]
        for raw in entry["consumer_paths"]:
            path = state.relative_path(raw)
            require(any(path == base or path.startswith(base + "/") for base in scope),
                    "Repository handoff consumer path must be in the initial source scope")
            require(not any(path == base or path.startswith(base + "/") for base in exclusions),
                    "Repository handoff consumer path cannot be excluded")


def observe_producers(value, consumer, *, workflow):
    """Resolve current verified producer artifacts without authorizing a consumer edit."""
    root = Path(value["_contract_path"]).parent
    result = []
    for entry in value.get("repo_handoffs", []):
        if entry["consumer"] != consumer:
            continue
        producer = entry["producer"]
        events = workflow.history(root / producer, value)
        workflow.require(events and events[-1][2].get("status") == "verified",
                         "Repository handoff requires a verified producer")
        workflow.validate_history(value["_contract_path"], producer)
        _, state_path, previous = events[-1]
        scope = sorted(set(previous.get("scope", [])) | set(previous.get("source_scope", [])))
        final = workflow.fresh(value, producer, previous["source_manifest"], scope, previous.get("excludes", []))
        manifest_path = previous.get("deliverable_manifest_path")
        delivery, _ = workflow.deliverable_binding(value, producer, manifest_path)
        workflow.require(delivery is not None and previous.get("artifact_hashes", {}).get(delivery["path"]) == delivery["sha256"],
                         "Repository handoff producer deliverable is not sealed")
        manifest = workflow.guarded_load(workflow.absolute_file(manifest_path, value), value)
        rows = [item for item in manifest.get("deliverables", []) if item.get("id") == entry["deliverable_id"]]
        workflow.require(len(rows) == 1 and isinstance(rows[0].get("sha256"), str),
                         "Repository handoff deliverable is missing from its manifest")
        matching = []
        for path in previous.get("gate_evidence_paths", []):
            evidence = workflow.guarded_load(workflow.absolute_file(path, value), value)
            if entry["producer_gate_id"] in {claim.get("id") for claim in evidence.get("claims", [])}:
                matching.append(path)
        workflow.require(len(matching) == 1, "Repository handoff producer gate evidence is missing or ambiguous")
        workflow.require(previous.get("artifact_hashes", {}).get(matching[0]) == workflow.guarded_sha(matching[0], value),
                         "Repository handoff producer gate evidence is not sealed")
        workflow.proof(value, producer, matching[0], final, entry["producer_gate_id"], "orchestrator", delivery=delivery)
        result.append({"producer": producer, "consumer": consumer, "state_path": str(state_path),
                       "state_sha256": workflow.guarded_sha(state_path, value), "deliverable": rows[0],
                       "deliverable_manifest": delivery, "producer_gate_path": matching[0],
                       "producer_gate_sha256": workflow.guarded_sha(matching[0], value),
                       "consumer_gate_id": entry["consumer_gate_id"],
                       "consumer_criterion_id": entry["consumer_criterion_id"], "consumer_paths": entry["consumer_paths"]})
    return result


def consumer_locks(value, consumer, *, workflow, journal):
    """Lock a consumer for writing and its declared producers for reading."""
    producers = sorted({entry["producer"] for entry in value.get("repo_handoffs", [])
                        if entry["consumer"] == consumer})
    roots = [value["repo_paths"][consumer], *(value["repo_paths"][repo] for repo in producers)]
    policies = workflow.read_policy(value)
    for root in roots:
        workflow.state.guard_excluded_paths(Path(root), policies, pinned=bool(policies))
    own = journal.repository_locks.paths([roots[0]], write=True)
    upstream = journal.repository_locks.paths(roots[1:], write=False) if producers else []
    result = sorted([*own, *upstream], key=lambda item: item["path"])
    if len({item["path"] for item in result}) != len(result):
        raise ValueError("Consumer and producer repository locks overlap")
    return result


def capture(value, consumer, previous_path, previous, *, workflow, journal, deadline=None):
    """Seal the current producer handoffs against a consumer ready state."""
    contract = Path(value["_contract_path"])
    root = contract.parent
    workflow.require(previous.get("status") == "ready", "Repository handoff requires a ready consumer")
    state_hash = workflow.guarded_sha(previous_path, value)
    directory = root / consumer / "handoffs"
    path = directory / (state_hash + ".json")
    policies = workflow.read_policy(value)
    workflow.state.guard_excluded_paths(directory, policies, scope=True, pinned=bool(policies))
    locks = consumer_locks(value, consumer, workflow=workflow, journal=journal)
    for item in locks:
        workflow.state.guard_excluded_paths(Path(item["path"]), policies, pinned=bool(policies))
    descriptors = journal.acquire_repository_locks(locks, deadline=deadline)
    try:
        events = workflow.history(root / consumer, value)
        workflow.require(events and events[-1][1] == Path(previous_path)
                         and workflow.guarded_sha(events[-1][1], value) == state_hash,
                         "Consumer state changed before handoff capture")
        scope = sorted(set(previous.get("scope", [])) | set(previous.get("source_scope", [])))
        workflow.fresh(value, consumer, previous["source_manifest"], scope, previous.get("excludes", []))
        observations = observe_producers(value, consumer, workflow=workflow)
        workflow.require(observations, "Consumer has no declared producer handoff")
        record = {"schema_version": 1, "run_id": value["run_id"], "consumer": consumer,
                  "contract_sha256": workflow.guarded_sha(contract, value), "state_path": str(previous_path),
                  "state_sha256": state_hash, "handoffs": observations}
        with workflow.state.open_directory(directory, create=True):
            pass
        try:
            journal.publish(path, record, policy_contract=str(contract))
        except FileExistsError:
            existing, _ = journal.read(path)
            if existing != record:
                raise ValueError("Repository handoff differs from its original observation")
        return {"handoff_path": str(path), "handoff_sha256": workflow.guarded_sha(path, value),
                "handoff_observations": observations}
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def validate_capture(value, consumer, previous_path, previous, *, workflow, journal, current=False, as_of=None):
    """Audit a sealed handoff against the referenced producer history and optional current source."""
    contract = Path(value["_contract_path"])
    root = contract.parent
    previous_path = Path(previous_path)
    workflow.require(previous_path.is_absolute() and previous_path.parent == root / consumer,
                     "Consumer handoff state must be in its repository history")
    state_hash = workflow.guarded_sha(previous_path, value)
    path = root / consumer / "handoffs" / (state_hash + ".json")
    workflow.guard_path(path, value)
    record, _ = journal.read(path)
    workflow.require(isinstance(record, dict) and set(record) == {"schema_version", "run_id", "consumer", "contract_sha256",
                     "state_path", "state_sha256", "handoffs"} and record.get("schema_version") == 1
                     and record.get("run_id") == value["run_id"] and record.get("consumer") == consumer
                     and record.get("contract_sha256") == workflow.guarded_sha(contract, value)
                     and record.get("state_path") == str(previous_path) and record.get("state_sha256") == state_hash
                     and previous.get("status") == "ready", "Invalid consumer handoff binding")
    declarations = [entry for entry in value.get("repo_handoffs", []) if entry["consumer"] == consumer]
    observations = record.get("handoffs")
    workflow.require(declarations and isinstance(observations, list) and len(observations) == len(declarations),
                     "Incomplete consumer handoff observations")
    sealed = [str(path)]
    for declaration, observed in zip(declarations, observations):
        producer = declaration["producer"]
        workflow.require(isinstance(observed, dict) and observed.get("producer") == producer
                         and observed.get("consumer") == consumer
                         and observed.get("consumer_gate_id") == declaration["consumer_gate_id"]
                         and observed.get("consumer_criterion_id") == declaration["consumer_criterion_id"]
                         and observed.get("consumer_paths") == declaration["consumer_paths"],
                         "Consumer handoff differs from its declaration")
        producer_path = Path(observed.get("state_path", ""))
        workflow.require(producer_path.parent == root / producer and producer_path.name.startswith("state-")
                         and workflow.guarded_sha(producer_path, value) == observed.get("state_sha256"),
                         "Producer handoff state changed")
        events = workflow.history(root / producer, value)
        workflow.validate_history(str(contract), producer)
        matches = [(index, event) for index, (_, event_path, event) in enumerate(events) if event_path == producer_path]
        workflow.require(len(matches) == 1 and matches[0][1].get("status") == "verified",
                         "Producer handoff does not name a verified history state")
        index, producer_state = matches[0]
        if as_of is not None:
            at = workflow.timestamp(as_of)
            workflow.require(workflow.timestamp(producer_state["at"]) <= at and
                             all(workflow.timestamp(event[2]["at"]) > at for event in events[index + 1:]),
                             "Producer handoff was not current when consumer work began")
        manifest_path = producer_state.get("deliverable_manifest_path")
        reference = observed.get("deliverable_manifest")
        workflow.require(isinstance(manifest_path, str) and Path(manifest_path).is_absolute()
                         and isinstance(reference, dict), "Invalid producer handoff manifest")
        manifest_file = workflow.absolute_file(manifest_path, value)
        workflow.require(reference == {"path": manifest_path, "sha256": workflow.guarded_sha(manifest_file, value)}
                         and producer_state.get("artifact_hashes", {}).get(manifest_path) == reference["sha256"],
                         "Producer handoff manifest changed")
        files = workflow.validate_deliverables(value, producer, manifest_path, historical=True)
        for item in files:
            workflow.require(producer_state.get("artifact_hashes", {}).get(item) == workflow.guarded_sha(item, value),
                             "Producer handoff deliverable snapshot is not sealed")
        manifest = workflow.guarded_load(workflow.absolute_file(manifest_path, value), value)
        rows = [row for row in manifest.get("deliverables", []) if row.get("id") == declaration["deliverable_id"]]
        workflow.require(len(rows) == 1 and rows[0] == observed.get("deliverable"),
                         "Producer handoff deliverable differs from its manifest")
        gate = observed.get("producer_gate_path")
        workflow.require(isinstance(gate, str) and Path(gate).is_absolute()
                         and gate in producer_state.get("gate_evidence_paths", []), "Invalid producer handoff gate path")
        gate_file = workflow.absolute_file(gate, value)
        workflow.require(workflow.guarded_sha(gate_file, value) == observed.get("producer_gate_sha256")
                         and producer_state.get("artifact_hashes", {}).get(gate) == observed.get("producer_gate_sha256"),
                         "Producer handoff gate evidence changed")
        proof = workflow.proof(value, producer, gate, workflow.event_manifest(value, producer, producer_state),
                               declaration["producer_gate_id"], "orchestrator",
                               historical_seals=producer_state["artifact_hashes"], delivery=reference)
        workflow.require(workflow.guarded_sha(producer_path, value) == observed["state_sha256"]
                         and workflow.guarded_sha(manifest_file, value) == reference["sha256"]
                         and workflow.guarded_sha(gate_file, value) == observed["producer_gate_sha256"],
                         "Producer handoff changed during validation")
        sealed.extend((str(producer_path), *files, *proof))
    if current:
        workflow.require(observe_producers(value, consumer, workflow=workflow) == observations,
                         "Producer handoff is no longer current")
    return {"handoff_path": str(path), "handoff_sha256": workflow.guarded_sha(path, value),
            "handoff_observations": observations, "sealed_paths": sorted(set(sealed))}


def implementation_capture(value, consumer, *, workflow, journal, current=True):
    """Resolve the producer versions sealed by the consumer's original implementation."""
    root = Path(value["_contract_path"]).parent
    events = workflow.history(root / consumer, value)
    implementations = [(index, event) for index, (_, _, event) in enumerate(events) if event.get("status") == "implemented"]
    workflow.require(len(implementations) == 1 and implementations[0][0] > 0,
                     "Consumer handoff requires one recorded implementation")
    index, implementation = implementations[0]
    previous_path, previous = events[index - 1][1:]
    phase_id = implementation.get("implementation_phase_id")
    workflow.require(isinstance(phase_id, str) and re.fullmatch(r"[A-Za-z0-9_-]+", phase_id),
                     "Consumer handoff needs an operation-bound implementer")
    phase_path = root / "telemetry" / (phase_id + "-start.json")
    phase = workflow.guarded_load(workflow.absolute_file(phase_path, value), value)
    workflow.require(isinstance(phase, dict) and phase.get("phase") == "implement" and phase.get("repo") == consumer
                     and phase.get("phase_id") == phase_id and phase.get("event") == "phase-start",
                     "Consumer handoff implementation phase is invalid")
    capture = validate_capture(value, consumer, previous_path, previous, workflow=workflow, journal=journal,
                               current=current, as_of=phase["at"])
    implementation_seals = implementation.get("artifact_hashes", {})
    workflow.require(isinstance(implementation_seals, dict)
                     and implementation_seals.get(str(phase_path)) == workflow.guarded_sha(phase_path, value)
                     and all(implementation_seals.get(path) == workflow.guarded_sha(path, value)
                             for path in capture["sealed_paths"]), "Consumer implementation handoff is not sealed")
    return capture, phase_path


def repair_reference(value, consumer, *, workflow, journal):
    """Return the immutable original handoff for a consumer repair, if required."""
    if (not value.get("telemetry_policy", {}).get("agent_handoff_binding_required")
            or not any(item.get("consumer") == consumer for item in value.get("repo_handoffs", []))):
        return None
    capture, _ = implementation_capture(value, consumer, workflow=workflow, journal=journal, current=True)
    return {"path": capture["handoff_path"], "sha256": capture["handoff_sha256"]}


def validate_consumption(value, consumer, verified, *, workflow, journal, current=True):
    """Verify consumer gates and acceptance bind the producer versions actually handed off."""
    declarations = [entry for entry in value.get("repo_handoffs", []) if entry["consumer"] == consumer]
    if not declarations:
        return []
    capture, phase_path = implementation_capture(value, consumer, workflow=workflow, journal=journal, current=current)
    seals = verified.get("artifact_hashes", {})
    workflow.require(isinstance(seals, dict) and seals.get(str(phase_path)) == workflow.guarded_sha(phase_path, value)
                     and all(seals.get(path) == workflow.guarded_sha(path, value)
                     for path in capture["sealed_paths"]), "Consumer handoff history is not sealed")
    manifest_path = verified.get("deliverable_manifest_path")
    if current:
        delivery, _ = workflow.deliverable_binding(value, consumer, manifest_path)
    elif any("required_at" in entry for entry in value.get("deliverables", {}).get(consumer, [])):
        workflow.require(isinstance(manifest_path, str) and Path(manifest_path).is_absolute(),
                         "Consumer deliverable manifest is missing")
        delivery = {"path": manifest_path, "sha256": workflow.guarded_sha(workflow.absolute_file(manifest_path, value), value)}
        workflow.require(seals.get(manifest_path) == delivery["sha256"], "Consumer deliverable manifest is not sealed")
    else:
        delivery = None
    final = workflow.event_manifest(value, consumer, verified)
    if current:
        scope = sorted(set(verified.get("scope", [])) | set(verified.get("source_scope", [])))
        final = workflow.fresh(value, consumer, verified["source_manifest"], scope, verified.get("excludes", []))
    assessment_path = verified.get("assessment_path")
    assessment = workflow.guarded_load(workflow.absolute_file(assessment_path, value), value)
    workflow.require(seals.get(assessment_path) == workflow.guarded_sha(assessment_path, value),
                     "Consumer handoff assessment is not sealed")
    sealed = [*capture["sealed_paths"], str(phase_path), assessment_path]
    for declaration, observed in zip(declarations, capture["handoff_observations"]):
        criteria = [row for row in assessment.get("criteria", []) if isinstance(row, dict)
                    and row.get("criterion_id") == declaration["consumer_criterion_id"]]
        workflow.require(len(criteria) == 1 and criteria[0].get("implementation") == "met"
                         and criteria[0].get("verification") == "verified" and criteria[0].get("evidence_paths"),
                         "Consumer handoff criterion is not verified")
        gates = []
        for path in verified.get("gate_evidence_paths", []):
            record = workflow.guarded_load(workflow.absolute_file(path, value), value)
            if declaration["consumer_gate_id"] in {claim.get("id") for claim in record.get("claims", [])}:
                gates.append((path, record))
        workflow.require(len(gates) == 1, "Consumer handoff gate is missing or ambiguous")
        gate_path, record = gates[0]
        workflow.require(seals.get(gate_path) == workflow.guarded_sha(gate_path, value),
                         "Consumer handoff gate evidence is not sealed")
        proof = workflow.proof(value, consumer, gate_path, final, declaration["consumer_gate_id"], "orchestrator",
                               historical_seals=None if current else seals, delivery=delivery)
        registry = workflow.checked_reference(value, record.get("local_input_binding"))
        rows = workflow.guarded_load(registry, value)
        producer_path = observed["deliverable"]["path"]
        matches = [row for row in rows if row.get("path") == producer_path]
        workflow.require(len(matches) == 1 and matches[0].get("sha256") == observed["deliverable"]["sha256"],
                         "Consumer gate did not bind the handed-off producer artifact")
        sealed.extend((gate_path, str(registry), *proof))
    return sorted(set(sealed))
