"""Build an honest whole-repository matrix from accepted slice contributions.

This module does not authorize a transition. The caller must independently
validate the slice gate, each accepted history and each matrix seal before
using the result, and must bind those inputs to the transition evidence.
"""

from pathlib import Path
from contextlib import contextmanager
from contextvars import ContextVar


_historical_gate_boundary = ContextVar("historical_slice_gate_boundary", default=False)
_historical_slice_cache = ContextVar("historical_slice_audit_cache", default=None)


def historical_gate_boundary_active():
    return _historical_gate_boundary.get()


def historical_slice_cache():
    return _historical_slice_cache.get()


@contextmanager
def historical_cache_scope(cache):
    """Share one audit's cache without enabling historical gate-prefix semantics."""
    token = _historical_slice_cache.set(cache)
    try:
        yield
    finally:
        _historical_slice_cache.reset(token)


@contextmanager
def historical_gate_boundary(cache=None):
    """Audit only gate-bound slice prefixes while replaying a repo history prefix."""
    token = _historical_gate_boundary.set(True)
    cache_token = _historical_slice_cache.set(cache if cache is not None else _historical_slice_cache.get())
    try:
        yield
    finally:
        _historical_slice_cache.reset(cache_token)
        _historical_gate_boundary.reset(token)


def build(value, repo, schedule, accepted_matrices):
    required = [criterion for criterion in value["criteria"]
                if criterion.get("mandatory") and repo in criterion["repos"]
                and criterion.get("assessment_repo", repo) == repo]
    required_ids = {criterion["id"] for criterion in required}
    slices = schedule.get("slices")
    if not isinstance(slices, list) or not isinstance(accepted_matrices, dict):
        raise ValueError("Invalid slice integration inputs")
    if len({item.get("id") for item in slices}) != len(slices):
        raise ValueError("Duplicate slice in integration schedule")
    if set(accepted_matrices) != {item["id"] for item in slices}:
        raise ValueError("Integration matrices do not match the approved slices")
    contributions = {identifier: [] for identifier in required_ids}
    for item in slices:
        identifier = item["id"]
        matrix = accepted_matrices[identifier]
        if (not isinstance(matrix, dict) or matrix.get("run_id") != value["run_id"]
                or matrix.get("repo") != repo or not isinstance(matrix.get("rows"), list)):
            raise ValueError("Invalid accepted slice matrix: " + identifier)
        rows = {}
        for row in matrix["rows"]:
            if not isinstance(row, dict):
                raise ValueError("Invalid slice matrix row: " + identifier)
            key = (row.get("criterion_id"), row.get("part"))
            if key in rows:
                raise ValueError("Duplicate slice matrix contribution: " + identifier)
            rows[key] = row
        for contribution in item["contributions"]:
            key = (contribution["criterion_id"], contribution["part"])
            row = rows.get(key)
            if not isinstance(row, dict):
                raise ValueError("Accepted matrix omits a scheduled contribution: " + identifier)
            assertion = row.get("assertion")
            if not isinstance(assertion, str) or not assertion.strip():
                raise ValueError("Slice contribution lacks an assertion: " + identifier)
            if key[0] in required_ids:
                contributions[key[0]].append((identifier, key[1], assertion))
    entries = []
    added_ids = {criterion["id"] for amendment in value.get("_fix_amendments", [])
                 for criterion in amendment["criteria"]}
    for criterion in required:
        identifier = criterion["id"]
        parts = contributions[identifier]
        if not parts:
            if identifier not in added_ids:
                raise ValueError("No accepted slice contributes to criterion: " + identifier)
            entries.append({"criterion_id": identifier,
                            "implementation": "Requirement added after the approved slice schedule",
                            "assertion": "The added requirement is assessed independently",
                            "status": "unverified", "reason": "The original schedule has no contribution for this addition",
                            "evidence_paths": []})
            continue
        entries.append({"criterion_id": identifier,
                        "implementation": "; ".join(slice_id + ": " + part for slice_id, part, _ in parts),
                        "assertion": "; ".join(slice_id + ": " + assertion for slice_id, _, assertion in parts),
                        "status": "unverified", "reason": "Whole-criterion verification is pending",
                        "evidence_paths": []})
    return {"schema_version": 2, "run_id": value["run_id"], "repo": repo, "criteria": entries}


def from_gate(contract_path, value, repo, gate_path, at, *, workflow):
    """Reconstruct the matrix from sealed acceptance states as of a boundary.

    The returned paths must be sealed by the caller's repository transition.
    Normally this audits all available history, including later states. During
    private repo-prefix replay it audits only the acceptance bound to the gate;
    the enclosing full audit remains responsible for all subsequent states.
    """
    contract = Path(contract_path)
    gate_path = str(workflow.run_local_path(value, gate_path, file=True))
    gate = workflow.guarded_load(gate_path, value)
    workflow.bound(value, repo, gate)
    workflow.check_seals(gate["artifact_hashes"], value)
    schedule_path = value["slice_schedules"][repo]["path"]
    schedule, plan = workflow.checked_slice_schedule(value, repo, schedule_path)
    if gate.get("schedule_sha256") != plan["schedule_sha256"]:
        raise ValueError("Slice integration gate has the wrong schedule")
    identifiers = {item["id"] for item in schedule["slices"]}
    if set(gate.get("slices", {})) != identifiers or set(gate.get("slice_authors", {})) != identifiers:
        raise ValueError("Slice integration gate does not bind every accepted slice")
    cutoff = workflow.timestamp(at)
    cache = _historical_slice_cache.get()
    if cache is None:
        cache = {}
    matrices, sealed = {}, [gate_path, schedule_path]
    for identifier in sorted(identifiers):
        events = workflow.history(contract.parent / repo / "slices" / identifier, value)
        eligible = [event for event in events if workflow.timestamp(event[2]["at"]) <= cutoff]
        if not eligible or eligible[-1][2].get("status") != "accepted":
            raise ValueError("Slice was not accepted at integration boundary: " + identifier)
        _, state_path, accepted = eligible[-1]
        state_hash = workflow.guarded_sha(state_path, value)
        if (gate["slices"][identifier] != state_hash
                or gate["artifact_hashes"].get(str(state_path)) != state_hash
                or accepted.get("author_agent_id") != gate["slice_authors"][identifier]
                or accepted.get("schedule_sha256") != plan["schedule_sha256"]):
            raise ValueError("Slice gate does not bind the accepted state: " + identifier)
        options = {"upto_state": str(state_path)} if _historical_gate_boundary.get() else {}
        workflow.audit_slice_history(str(contract), repo, identifier, strict=True, cache=cache,
                                     inherited_policy=workflow.read_policy(value),
                                     expected_sha256=value.get("_expected_contract_sha256"), **options)
        matrix_path = str(workflow.run_local_path(value, accepted.get("matrix_path"), file=True))
        matrix_hash = workflow.guarded_sha(matrix_path, value)
        if accepted.get("artifact_hashes", {}).get(matrix_path) != matrix_hash:
            raise ValueError("Accepted slice matrix seal changed: " + identifier)
        matrices[identifier] = workflow.guarded_load(matrix_path, value)
        sealed.extend((str(state_path), matrix_path))
    return build(value, repo, schedule, matrices), sealed
