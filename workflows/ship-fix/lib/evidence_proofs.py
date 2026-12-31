"""Validate requirement, gate and finding evidence against bound source."""

from pathlib import Path
from typing import Any, Callable, NamedTuple

UNSPECIFIED_DELIVERY = object()


class EvidenceProofAccess(NamedTuple):
    unique_ids: Callable[..., Any]
    spec: Callable[..., Any]
    check_command: Callable[..., Any]
    check_seals: Callable[..., Any]
    requirement_amendment_suffix: Callable[..., Any]
    amended_execution_binding: Callable[..., Any]
    amended_static_binding: Callable[..., Any]
    validate_delivery_reference: Callable[..., Any]
    capture_policy: Callable[..., Any]
    manifest: Callable[..., Any]
    fresh: Callable[..., Any]
    event_manifest: Callable[..., Any]
    bound: Callable[..., Any]


class EvidenceProofs:
    """Verify evidence and its immutable artifacts without executing checks."""

    def __init__(self, state, artifacts, bindings, access):
        self.state = state
        self.artifacts = artifacts
        self.bindings = bindings
        self.access = access

    def proof(
        self,
        value,
        repo,
        path,
        final,
        identifier,
        producer=None,
        expected_status="passed",
        *,
        historical_seals=None,
        delivery=UNSPECIFIED_DELIVERY,
        record_snapshot=None,
        execution_snapshots=None,
    ):
        if record_snapshot is None:
            record = self.artifacts.guarded_load(self.artifacts.absolute_file(path, value), value)
        else:
            self.artifacts.absolute_file(path, value)
            record = record_snapshot
        self.access.bound(value, repo, record)
        claims = record.get("claims")
        self.state.require(isinstance(claims, list) and claims, "Evidence needs explicit claims/assertions")
        self.access.unique_ids(claims, "evidence claims")
        for claim in claims:
            self.state.text(claim.get("assertion"), "claim assertion")
        self.state.require(
            identifier in {x["id"] for x in claims}, "Evidence does not prove requested criterion"
        )
        is_fix_addition = any(
            identifier in {item["id"] for item in registration["criteria"]}
            for registration in value.get("_fix_amendments", [])
        )
        if self.access.requirement_amendment_suffix(value, identifier):
            self.state.require(
                record.get("amendment_sha256") in self.access.requirement_amendment_suffix(value, identifier),
                "Evidence lacks amendment binding",
            )
        expected = self.access.spec(value, repo, identifier)
        self.state.require(
            record.get("kind") == expected["kind"], "Evidence changes required verification kind"
        )
        if producer:
            self.state.require(record.get("producer") == producer, "Check was not independently executed")
        self.state.require(record.get("status") == expected_status, "Required evidence did not pass")
        if expected.get("command") or expected.get("argv"):
            self.state.require(
                record.get("command") == self.access.check_command(expected), "Wrong check command"
            )
        self.bindings.execution_binding(record, value)
        for field in ("environment", "data_scope"):
            if expected.get(field):
                self.state.require(record.get(field) == expected[field], f"Wrong evidence {field}")
        self.state.evidence(
            record,
            final,
            self.artifacts.repo_read_excludes(value, repo),
            historical=historical_seals is not None,
            guard=lambda path: self.artifacts.guard_path(path, value),
            loader=lambda path: self.artifacts.guarded_load(path, value),
            file_check=lambda path: bool(self.artifacts.absolute_file(path, value)),
        )
        paths = [path, record["before_manifest"], record["after_manifest"], *record["artifact_paths"]]
        hashes = record.get("artifact_hashes")
        self.state.require(
            isinstance(hashes, dict) and set(hashes) == set(paths[1:]), "Missing evidence artifact hashes"
        )
        if historical_seals is None:
            self.access.check_seals(hashes, value)
        else:
            self.state.require(
                all(historical_seals.get(str(Path(p))) == digest for p, digest in hashes.items()),
                "Historical evidence does not match its state seals",
            )
        if is_fix_addition:
            validate_added = (
                self.access.amended_execution_binding
                if expected["kind"] == "empirical"
                else self.access.amended_static_binding
            )
            if expected["kind"] == "empirical" and execution_snapshots is not None:
                paths += validate_added(value, repo, record, expected, historical=historical_seals is not None,
                                        snapshots=execution_snapshots)
            else:
                paths += validate_added(value, repo, record, expected, historical=historical_seals is not None)
        self.bindings.validate_input_binding(value, repo, record, historical=historical_seals is not None)
        if delivery is not UNSPECIFIED_DELIVERY:
            self.bindings.match_delivery_reference(record, delivery)
            if delivery is not None:
                self.state.require(
                    hashes.get(delivery["path"]) == delivery["sha256"],
                    "Deliverable manifest must be sealed in evidence",
                )
        else:
            self.access.validate_delivery_reference(
                value, repo, record, historical=historical_seals is not None
            )
        for dependency, dependency_path in (
            () if is_fix_addition else record.get("dependency_manifests", {}).items()
        ):
            self.state.require(dependency in value["repos"], "Unknown evidence dependency")
            dep = self.access.manifest(value, dependency, dependency_path)
            if historical_seals is None:
                _, excludes = (
                    self.access.capture_policy(value["_contract_path"], dependency)
                    if value.get("_contract_path")
                    else ([], [])
                )
                self.access.fresh(value, dependency, dependency_path, list(dep["files"]), excludes)
            paths.append(dependency_path)
        # A criterion spanning repositories must name the source versions it depends on.
        dependencies = set(expected.get("repos", [])) - {repo}
        self.state.require(
            dependencies <= set(record.get("dependency_manifests", {})), "Missing cross-repo source binding"
        )
        return paths

    def gate_failure_proof(self, value, repo, path, previous, *, historical_seals=None):
        failure = self.artifacts.guarded_load(self.artifacts.absolute_file(path, value), value)
        claims = failure.get("claims", [])
        self.state.require(claims, "Gate fix needs recorded failed check")
        identifier = claims[0]["id"]
        allowed = {x["id"] for group in ("required_gates", "pre_review_checks") for x in value[group][repo]}
        self.state.require(identifier in allowed, "Gate failure does not name a declared gate")
        paths = self.proof(
            value,
            repo,
            path,
            self.access.event_manifest(value, repo, previous),
            identifier,
            "orchestrator",
            expected_status="failed",
            historical_seals=historical_seals,
        )
        if historical_seals is not None:
            self.state.require(
                {str(Path(path)) for path in paths} <= historical_seals.keys(),
                "Historical gate failure proof is not sealed",
            )
        return paths

    def finding_proof(self, value, repo, path, final, identifier, kind, historical_seals=None):
        record = self.artifacts.guarded_load(self.artifacts.absolute_file(path, value), value)
        self.access.bound(value, repo, record)
        self.state.require(
            record.get("kind") == kind and record.get("status") == "passed", "Finding proof unverified"
        )
        claims = record.get("claims", [])
        self.access.unique_ids(claims, "finding claims")
        self.state.require(identifier in {c["id"] for c in claims}, "Wrong finding proof")
        for claim in claims:
            self.state.text(claim.get("assertion"), "finding assertion")
        self.state.evidence(
            record,
            final,
            self.artifacts.repo_read_excludes(value, repo),
            historical=historical_seals is not None,
            guard=lambda path: self.artifacts.guard_path(path, value),
            loader=lambda path: self.artifacts.guarded_load(path, value),
            file_check=lambda path: bool(self.artifacts.absolute_file(path, value)),
        )
        paths = [record["before_manifest"], record["after_manifest"], *record["artifact_paths"]]
        hashes = record.get("artifact_hashes")
        self.state.require(
            isinstance(hashes, dict) and set(hashes) == set(paths), "Missing finding artifact hashes"
        )
        if historical_seals is None:
            self.access.check_seals(hashes, value)
        else:
            self.state.require(
                all(historical_seals.get(p) == digest for p, digest in hashes.items()),
                "Historical finding proof does not match its state seals",
            )
        if "input_bindings" in record or "deliverable_binding" in record:
            self.bindings.execution_binding(record, value)
            self.bindings.validate_input_binding(value, repo, record, historical=historical_seals is not None)
            self.access.validate_delivery_reference(
                value, repo, record, historical=historical_seals is not None
            )
        return [path, *paths]

    def applied_findings(self, value, repo, path, review_path, final, historical_seals=None):
        result = self.artifacts.guarded_load(self.artifacts.absolute_file(path, value), value)
        self.access.bound(value, repo, result)
        findings = self.artifacts.guarded_load(self.artifacts.absolute_file(review_path, value), value)
        self.state.applied(result, findings)
        kinds = {item["id"]: item["verification_kind"] for item in findings["findings"]}
        sealed = [path]
        for item in result["applied"]:
            kind = kinds[item["id"]]
            self.state.require(item.get("verification_kind") == kind, "Applied kind mismatch")
            self.state.require(item.get("evidence_paths"), "Applied finding needs evidence")
            for proof_path in item["evidence_paths"]:
                sealed += self.finding_proof(
                    value, repo, proof_path, final, item["id"], kind, historical_seals
                )
        return result, sealed

    def check_set(self, value, repo, group, paths, final, *, delivery=UNSPECIFIED_DELIVERY):
        self.state.require(isinstance(paths, list), f"Missing {group} evidence")
        sealed = []
        for item in value[group][repo]:
            matches = [
                p
                for p in paths
                if item["id"]
                in {
                    x.get("id")
                    for x in self.artifacts.guarded_load(self.artifacts.absolute_file(p, value), value).get("claims", [])
                }
            ]
            self.state.require(matches, f"Missing check: {item['id']}")
            sealed += self.proof(
                value, repo, matches[-1], final, item["id"], "orchestrator", delivery=delivery
            )
        return sealed
