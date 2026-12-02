"""Validate review findings, dispositions, and evidence records."""

from pathlib import Path


def findings(value, repo, round_number, manifest=None, prior=(), *, require, text, relative_path, severities):
    require(isinstance(value, dict), "Findings must be an object")
    require(value.get("repo") == repo and value.get("round") == round_number, "Wrong repo/round")
    require(type(value.get("round")) is int and round_number > 0, "Invalid round")
    require(isinstance(value.get("findings"), list), "Missing findings array")
    if manifest is not None:
        require(value.get("source_fingerprint") == manifest["fingerprint"], "Stale review fingerprint")
        coverage = value.get("coverage")
        require(isinstance(coverage, dict) and isinstance(coverage.get("read"), list)
                and isinstance(coverage.get("skipped"), list), "Missing review coverage")
    old_ids = {entry["id"] for history in prior for entry in history["findings"]}
    suffixes = [int(item[len(repo) + 1:]) for item in old_ids
                if item.startswith(repo + "-") and item[len(repo) + 1:].isdigit()]
    maximum = max(suffixes, default=0)
    seen = set()
    for entry in value["findings"]:
        require(isinstance(entry, dict), "Finding must be an object")
        identifier = entry.get("id")
        text(identifier, "id")
        require(identifier not in seen, f"Duplicate finding ID: {identifier}")
        seen.add(identifier)
        require(identifier.startswith(repo + "-") and identifier[len(repo) + 1:].isdigit(),
                "Invalid finding ID")
        require(entry.get("severity") in severities, "Invalid severity")
        require(entry.get("status") in {"new", "recurring", "regressed"}, "Invalid finding status")
        if entry["status"] == "new":
            require(identifier not in old_ids and int(identifier[len(repo) + 1:]) > maximum,
                    "New finding reuses a historical ID")
        else:
            require(identifier in old_ids, "Carry-forward ID missing from prior history")
        relative_path(entry.get("file"))
        require(type(entry.get("line")) is int and entry["line"] > 0, "Invalid finding line")
        for field in ("category", "description", "recommendation", "failure_scenario", "verification_expectation"):
            text(entry.get(field), field)
        require(isinstance(entry.get("criterion_ids"), list)
                and all(isinstance(item, str) for item in entry["criterion_ids"]), "Invalid criterion IDs")


def applied(value, review, *, require, text):
    require(isinstance(value, dict) and value.get("round") == review["round"], "Wrong applied round")
    expected = [entry["id"] for entry in review["findings"]]
    require(len(expected) == len(set(expected)), "Duplicate source finding IDs")
    seen = []
    for group in ("applied", "failed", "skipped"):
        require(isinstance(value.get(group), list), f"Missing {group} array")
        for entry in value[group]:
            require(isinstance(entry, dict), f"Invalid {group} entry")
            text(entry.get("id"), "id")
            text(entry.get("verified" if group == "applied" else "reason"), "evidence/reason")
            seen.append(entry["id"])
    require(len(seen) == len(set(seen)) and set(seen) == set(expected),
            "Each finding must occur exactly once in applied/failed/skipped")


def evidence(value, final, read_excludes=(), *, historical, guard, loader, file_check, require, text, checked_manifest, match, match_source):
    require(isinstance(value, dict), "Evidence must be an object")
    for field in ("criterion_id", "environment", "data_scope"):
        text(value.get(field), field)
    require(value.get("producer") in {"implementer", "orchestrator", "reviewer", "checker"}, "Invalid evidence producer")
    if value.get("producer") in {"reviewer", "checker"}:
        require(value.get("kind") == "static", "Reviewer/checker evidence must be read-only inspection")
    require(value.get("kind") in {"static", "empirical"}, "Invalid evidence kind")
    require(value.get("status") in {"passed", "failed", "unverified"}, "Invalid evidence status")
    if value["status"] != "passed":
        text(value.get("reason"), "failure/unverified reason")
    if value["kind"] == "empirical":
        text(value.get("command"), "command")
        if value["status"] == "unverified":
            require(value.get("exit_code") is None, "Unverified check must not claim an exit status")
        else:
            require(type(value.get("exit_code")) is int, "Missing actual exit code")
            require((value["exit_code"] == 0) == (value["status"] == "passed"), "Exit/status mismatch")
    else:
        text(value.get("assertion"), "static assertion")
    artifacts = value.get("artifact_paths")
    require(isinstance(artifacts, list) and bool(artifacts), "Missing evidence artifacts")
    for path in artifacts:
        require(Path(path).is_absolute() and (historical or (file_check(path) if file_check else guard(path).is_file())),
                f"Missing absolute artifact: {path}")
    after = checked_manifest(guard(value["after_manifest"]), loader=loader)
    match(checked_manifest(guard(value["before_manifest"]), loader=loader), after)
    match_source(after, final, read_excludes)
