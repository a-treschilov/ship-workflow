"""Bind a checker's cross-repository inputs to verified producer histories."""

from pathlib import Path
import json


def required(value, owner):
    """Return mandatory cross-repository criteria grouped by earlier participant."""
    repos = value.get("repos", [])
    if owner not in repos:
        raise ValueError("Unknown cross-repository checker owner")
    result = {}
    for criterion in value.get("criteria", []):
        if criterion.get("mandatory") is not True or criterion.get("assessment_repo") != owner:
            continue
        for repo in criterion.get("repos", []):
            if repo != owner:
                if repo not in repos or repos.index(repo) >= repos.index(owner):
                    raise ValueError("Cross-repository checker dependency must precede its owner")
                result.setdefault(repo, []).append(criterion["id"])
    return {repo: sorted(set(result[repo])) for repo in repos if repo in result}


def criterion_manifests(observation, criterion_id):
    """Select only producer manifests needed for this criterion."""
    return {row["repo"]: row["source_manifest"] for row in observation["dependencies"]
            if criterion_id in row["criteria"]}


def read_policy_marker(value, owner, *, workflow):
    policies = {repo: list(workflow.repo_read_excludes(value, repo)) for repo in required(value, owner)}
    return "CROSS_REPO_READ_POLICY_JSON=" + json.dumps(policies, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def observe(contract, value, owner, *, workflow):
    """Read current verified producer states and their actual captured sources."""
    contract = Path(contract)
    root = contract.parent
    dependencies = required(value, owner)
    rows = []
    for repo, criteria in dependencies.items():
        events = workflow.history(root / repo, value)
        workflow.require(events and events[-1][2].get("status") == "verified",
                         "Cross-repository checker requires a verified producer")
        workflow.validate_history(str(contract), repo)
        _, state_path, event = events[-1]
        state_sha = workflow.guarded_sha(state_path, value)
        source_path = event.get("source_manifest")
        workflow.require(isinstance(source_path, str) and Path(source_path).is_absolute(),
                         "Cross-repository producer has no source manifest")
        source_sha = workflow.guarded_sha(source_path, value)
        workflow.require(event.get("artifact_hashes", {}).get(source_path) == source_sha,
                         "Cross-repository producer source is not sealed")
        scope = sorted(set(event.get("scope", [])) | set(event.get("source_scope", [])))
        source = workflow.fresh(value, repo, source_path, scope, event.get("excludes", []))
        workflow.fresh_non_git_inventory(value, repo, event)
        after = workflow.history(root / repo, value)
        workflow.require(after and after[-1][1] == state_path and workflow.guarded_sha(state_path, value) == state_sha,
                         "Cross-repository producer changed during observation")
        rows.append({"repo": repo, "criteria": criteria, "state_path": str(state_path), "state_sha256": state_sha,
                     "source_manifest": source_path, "source_sha256": source_sha,
                     "source_fingerprint": source["fingerprint"]})
    return {"schema_version": 1, "owner": owner, "dependencies": rows}


def verify(contract, value, owner, observation, *, workflow, current=False, as_of=None):
    """Revalidate immutable producer history; optionally require its current source."""
    contract = Path(contract)
    expected = required(value, owner)
    workflow.require(isinstance(observation, dict) and set(observation) == {"schema_version", "owner", "dependencies"}
                     and type(observation.get("schema_version")) is int and observation["schema_version"] == 1
                     and observation.get("owner") == owner and isinstance(observation.get("dependencies"), list),
                     "Invalid cross-repository checker observation")
    rows = observation["dependencies"]
    workflow.require([row.get("repo") for row in rows if isinstance(row, dict)] == list(expected),
                     "Cross-repository checker dependencies differ from the contract")
    sealed = []
    for row in rows:
        workflow.require(isinstance(row, dict) and set(row) == {"repo", "criteria", "state_path", "state_sha256",
                         "source_manifest", "source_sha256", "source_fingerprint"}
                         and row.get("criteria") == expected[row["repo"]], "Invalid cross-repository dependency")
        repo = row["repo"]
        state_path = Path(row["state_path"])
        workflow.require(state_path.is_absolute() and state_path.parent == contract.parent / repo
                         and workflow.guarded_sha(state_path, value) == row["state_sha256"],
                         "Cross-repository producer state changed")
        events = workflow.history(contract.parent / repo, value)
        workflow.validate_history(str(contract), repo)
        matches = [(index, event) for index, (_, path, event) in enumerate(events) if path == state_path]
        workflow.require(len(matches) == 1 and matches[0][1].get("status") == "verified",
                         "Cross-repository checker does not bind a verified producer")
        index, event = matches[0]
        if as_of is not None:
            at = workflow.timestamp(as_of)
            workflow.require(workflow.timestamp(event["at"]) <= at and
                             all(workflow.timestamp(item[2]["at"]) > at for item in events[index + 1:]),
                             "Cross-repository producer was not current at checker start")
        source_path = row["source_manifest"]
        workflow.require(event.get("source_manifest") == source_path
                         and event.get("artifact_hashes", {}).get(source_path) == row["source_sha256"]
                         and workflow.guarded_sha(source_path, value) == row["source_sha256"],
                         "Cross-repository producer source changed")
        source = workflow.event_manifest(value, repo, event)
        workflow.require(source.get("fingerprint") == row["source_fingerprint"],
                         "Cross-repository producer fingerprint differs")
        if current:
            workflow.require(index == len(events) - 1, "Cross-repository producer history advanced")
            scope = sorted(set(event.get("scope", [])) | set(event.get("source_scope", [])))
            workflow.fresh(value, repo, source_path, scope, event.get("excludes", []))
            workflow.fresh_non_git_inventory(value, repo, event)
            after = workflow.history(contract.parent / repo, value)
            workflow.require(after and after[-1][1] == state_path
                             and workflow.guarded_sha(state_path, value) == row["state_sha256"],
                             "Cross-repository producer changed during verification")
        sealed.extend((str(state_path), source_path))
    return sorted(set(sealed))
