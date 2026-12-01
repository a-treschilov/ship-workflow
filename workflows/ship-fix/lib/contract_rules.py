"""Validation of contract checks, prerequisites and acceptance criteria."""

from pathlib import Path
import re


def validate_contract_criteria(value, repos, *, state, unique_ids):
    """Validate frozen acceptance criteria and return their identifiers."""
    require = state.require
    ids = unique_ids(value.get("criteria"), "criteria")
    require(ids, "Acceptance criteria cannot be empty")
    for criterion in value["criteria"]:
        require(criterion.get("kind") in {"static", "empirical"}, "Invalid criterion kind")
        require(type(criterion.get("mandatory")) is bool, "Criterion needs mandatory flag")
        require(
            isinstance(criterion.get("repos"), list)
            and criterion["repos"]
            and set(criterion["repos"]) <= set(repos),
            "Invalid criterion repos",
        )
        if "assessment_repo" in criterion:
            owner = criterion["assessment_repo"]
            require(
                criterion["mandatory"] and len(set(criterion["repos"])) > 1,
                "Deferred assessment requires a mandatory cross-repo criterion",
            )
            require(
                owner in criterion["repos"] and owner == max(criterion["repos"], key=repos.index),
                "Deferred assessment must belong to the last participating repo",
            )
        for field in ("requirement", "source", "verification", "environment", "data_scope"):
            state.text(criterion.get(field), field)
    for criterion in value["criteria"]:
        if "assessment_repo" in criterion:
            for participant in criterion["repos"]:
                require(
                    any(
                        c.get("mandatory") and c.get("repos") == [participant] and "assessment_repo" not in c
                        for c in value["criteria"]
                    ),
                    f"Deferred cross-repo criterion needs a local criterion for {participant}",
                )
    return ids


def validate_fix_amendment_criteria(value, criteria, *, state, unique_ids):
    """Validate additional mandatory criteria without changing the frozen contract."""
    require = state.require
    identifiers = unique_ids(criteria, "amendment criteria")
    require(identifiers, "Amendment needs at least one criterion")
    existing = {item["id"] for item in value["criteria"]}
    for group in ("required_gates", "pre_review_checks", "preflight_checks"):
        for checks in value[group].values():
            existing.update(item["id"] for item in checks)
    existing.update(item["id"] for item in value.get("prerequisites", []))
    require(not identifiers & existing, "Amendment criterion IDs already exist")
    repos = value["repos"]
    for criterion in criteria:
        require(criterion.get("mandatory") is True, "Amendment criteria must be mandatory")
        require(criterion.get("kind") in {"static", "empirical"}, "Invalid amendment criterion kind")
        participants = criterion.get("repos")
        require(
            isinstance(participants, list)
            and participants
            and len(participants) == len(set(participants))
            and set(participants) <= set(repos),
            "Invalid amendment criterion repos",
        )
        for field in ("requirement", "source", "verification", "environment", "data_scope"):
            state.text(criterion.get(field), "amendment criterion " + field)
        if "assessment_repo" in criterion:
            require(
                len(participants) > 1
                and criterion["assessment_repo"] in participants
                and criterion["assessment_repo"] == max(participants, key=repos.index),
                "Amendment assessment must belong to the last participating repo",
            )
            for participant in participants:
                require(
                    any(
                        item.get("mandatory")
                        and item.get("repos") == [participant]
                        and "assessment_repo" not in item
                        for item in [*value["criteria"], *criteria]
                    ),
                    f"Deferred amendment criterion needs a local criterion for {participant}",
                )


def validate_contract_checks(
    value, repos, ids, *, state, unique_ids, store_file, guard_path, require_local_mode, check_command
):
    """Validate declared checks, prerequisites and review passes for the included repos."""
    require = state.require
    for group in ("required_gates", "pre_review_checks", "preflight_checks"):
        require(set(value.get(group, {})) == set(repos), f"Missing repo in {group}")
        for repo in repos:
            entries = value[group][repo]
            unique_ids(entries, group)
            require(entries, f"Empty {group} for {repo}; declare justified inspection when no runner exists")
            for entry in entries:
                require(entry.get("kind") in {"static", "empirical"}, "Invalid check kind")
                state.text(entry.get("verification"), "check verification")
                inputs = entry.get("input_paths", [])
                require(isinstance(inputs, list), "Invalid check input_paths")
                for input_path in inputs:
                    require(
                        isinstance(input_path, str) and Path(input_path).is_absolute(),
                        "Check input path must be absolute",
                    )
                require(len(inputs) == len(set(inputs)), "Duplicate check input_paths")
                external = entry.get("external_input_stores", {})
                require(
                    isinstance(external, dict) and set(external) <= set(inputs),
                    "Invalid external_input_stores",
                )
                if external:
                    require(
                        entry["kind"] == "empirical" and "argv" in entry,
                        "STORE check inputs require an empirical argv check",
                    )
                for input_path, name in external.items():
                    store_file(value, input_path, name)
                if value.get("external_stores"):
                    for input_path in set(inputs) - external.keys():
                        guard_path(input_path, value)
                        require_local_mode(input_path, value)
                if entry["kind"] == "empirical":
                    require(
                        ("command" in entry) != ("argv" in entry),
                        "Check needs exactly one of command or argv",
                    )
                    if "argv" in entry:
                        argv = entry["argv"]
                        require(
                            isinstance(argv, list) and argv and all(isinstance(a, str) and a for a in argv),
                            "Check argv must be a non-empty list of non-empty strings",
                        )
                    require(not re.search(r"<[^>]+>", check_command(entry)), "Unresolved command placeholder")
    for repo in repos:
        all_checks = [
            x for g in ("required_gates", "pre_review_checks", "preflight_checks") for x in value[g][repo]
        ]
        require(len({x["id"] for x in all_checks}) == len(all_checks), "Check IDs overlap")
        require(not ids & {x["id"] for x in all_checks}, "Check/criterion IDs overlap")
    unique_ids(value.get("prerequisites", []), "prerequisites")
    for entry in value.get("prerequisites", []):
        require(entry.get("kind") in {"static", "empirical"}, "Invalid prerequisite kind")
        require(entry.get("repo") in repos, "Prerequisite needs an included repo")
        state.text(entry.get("verification"), "prerequisite verification")
        require(entry.get("evidence_paths"), "Prerequisite requires proof")
    require(isinstance(value.get("cross_repo_contracts", []), list), "Invalid cross-repo contracts")
    for item in value.get("cross_repo_contracts", []):
        require(item.get("criterion_id") in ids, "Cross-repo contract must reference a criterion")
    for repo in repos:
        passes = value.get("required_passes", {}).get(repo)
        require(isinstance(passes, list) and len(set(passes)) == len(passes), "Missing required passes")
        for item in passes:
            state.text(item, "rubric pass")
