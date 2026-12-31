"""Derive scoped slice owners from independently attributed failed checks.

This is a routing calculation, not an authorization. The caller must authenticate
the observer and the accepted slice histories before using its output.
"""


def route(observations, failed_ids, items, owners, names, source_scope, *, workflow, groups=None):
    if (not isinstance(observations, list) or not isinstance(failed_ids, set) or not failed_ids
            or not all(isinstance(item, str) and item for item in failed_ids)):
        raise ValueError("Invalid failed-check attribution input")
    rows, seen, unresolved = [], set(), []
    for observation in observations:
        if (not isinstance(observation, dict) or set(observation) != {"check_id", "status", "paths", "assertion", "sites"}
                or observation.get("check_id") not in failed_ids or observation["check_id"] in seen
                or observation.get("status") not in {"attributed", "unverified"}
                or not isinstance(observation.get("assertion"), str) or not observation["assertion"].strip()
                or not isinstance(observation.get("paths"), list) or not isinstance(observation.get("sites"), list)
                or not all(isinstance(site, str) and site for site in observation["sites"])):
            raise ValueError("Invalid independent failed-check observation")
        check_id = observation["check_id"]
        seen.add(check_id)
        paths = observation["paths"]
        if (observation["status"] == "unverified" or not paths or not observation["sites"]):
            unresolved.append({"check_id": check_id, "reason": "Independent attribution is incomplete"})
            continue
        if not all(isinstance(path, str) for path in paths):
            raise ValueError("Invalid attributed path")
        normalized = [workflow.state.relative_path(path) for path in paths]
        keys = [names.key(path) for path in normalized]
        if len(set(keys)) != len(keys):
            raise ValueError("Duplicate attributed paths")
        for path, key in zip(normalized, keys):
            candidates = sorted(identifier for identifier, item in items.items()
                                if workflow.in_scope(path, item["write_scope"], names))
            path_owners = sorted(set(owners.get(key, []))) if key in source_scope else []
            if not set(path_owners) <= set(candidates):
                raise ValueError("Observed owner is outside its approved slice scope")
            row = {"check_id": check_id, "path": path, "owner_slices": path_owners,
                   "candidate_slices": candidates, "assertion": observation["assertion"],
                   "sites": observation["sites"]}
            rows.append(row)
            if len(path_owners) != 1:
                unresolved.append({"check_id": check_id, "path": path, "owner_slices": path_owners,
                                   "reason": "The original writer is missing or ambiguous"})
    if seen != failed_ids:
        raise ValueError("Independent observation does not cover every failed check")
    changed = {row["owner_slices"][0] for row in rows if len(row["owner_slices"]) == 1}
    affected = set(changed)
    while True:
        expanded = affected | {identifier for identifier, item in items.items() if set(item["depends_on"]) & affected}
        if expanded == affected:
            break
        affected = expanded
    edit_paths = {identifier: sorted({row["path"] for row in rows if row["owner_slices"] == [identifier]})
                  for identifier in sorted(changed)}
    result = {"status": "needs-routing" if unresolved else "ready", "findings": rows, "unresolved": unresolved,
              "edited_slices": sorted(changed), "dependent_slices": sorted(affected - changed), "edit_paths": edit_paths}
    if groups is not None:
        if (not isinstance(groups, list) or not all(isinstance(group, list) for group in groups)
                or any(not isinstance(identifier, str) or identifier not in items for group in groups for identifier in group)):
            raise ValueError("Invalid slice execution order")
        ordered = [identifier for group in groups for identifier in sorted(group)]
        if len(ordered) != len(set(ordered)) or set(ordered) != set(items):
            raise ValueError("Slice execution order does not cover the schedule")
        position = {identifier: index for index, group in enumerate(groups) for identifier in group}
        if any(dependency not in position or position[dependency] >= position[identifier]
               for identifier, item in items.items() for dependency in item["depends_on"]):
            raise ValueError("Slice execution order violates dependencies")
        result["execution_order"] = [identifier for identifier in ordered if identifier in affected]
    return result
