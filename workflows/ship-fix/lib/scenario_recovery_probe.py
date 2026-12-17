"""Bind a dependency observation to an independently recorded scenario failure."""

import importlib.util
from pathlib import Path
import re


def scenario_module():
    spec = importlib.util.spec_from_file_location("ship_recovery_scenario", Path(__file__).with_name("autonomous_scenario_operation.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def declaration(contract, value, repo, state_path, phase_id, check_id, *, workflow, journal, runtime):
    if check_id != "scenario.probe" or not re.fullmatch(r"auto-scenario-[0-9a-f]{64}(?:-retry-[1-9][0-9]*)?", phase_id):
        raise ValueError("Recovery observation does not name a scenario")
    probes = value.get("acceptance", {}).get("scenario_probes", {})
    check = probes.get(repo) if isinstance(probes, dict) else None
    if not isinstance(check, dict) or "recovery_probe" not in check:
        raise ValueError("Scenario has no declared dependency observation")
    path = contract.parent / "operations" / (phase_id + "-scenario-task.json")
    runtime.guard(contract, [path])
    saved, _ = journal.read(path)
    own = saved.get("states", {}).get(repo) if isinstance(saved, dict) and isinstance(saved.get("states"), dict) else None
    if (not isinstance(saved, dict) or saved.get("id") != phase_id or saved.get("repo") != repo
            or not isinstance(own, dict) or own.get("state_path") != str(state_path)
            or own.get("state_sha256") != workflow.guarded_sha(state_path, value)
            or not isinstance(saved.get("locks"), list)):
        raise ValueError("Scenario recovery does not bind its predecessor")
    failure = contract.parent / "scenario-observations" / repo / phase_id / "observation.json"
    return check["recovery_probe"], saved["locks"], failure, saved


def preflight(contract, value, task, *, workflow, journal, runtime):
    repo, phase_id = task["repo"], task["phase_id"]
    declared, locks, failure, saved = declaration(contract, value, repo, Path(task["state_path"]), phase_id,
                                                   task["check_id"], workflow=workflow, journal=journal, runtime=runtime)
    if task["argv"] != declared.get("argv") or task["locks"] != locks or task["failure_path"] != str(failure):
        raise ValueError("Scenario recovery differs from the declared observation")
    scenario = scenario_module()
    project = Path(saved.get("cwd", ""))
    if not project.is_absolute():
        raise ValueError("Scenario recovery has no absolute project")
    record = scenario.validate_finished(project, contract, value, saved)
    expected = "reproduced" if saved.get("boundary") == "before" else "observed-success"
    if record.get("status") == expected:
        raise ValueError("Scenario recovery requires a failed observation")
    paths = [failure, *scenario.operation_artifacts(contract, value, phase_id),
             *(Path(path) for path in record["artifact_hashes"]),
             *(Path(item["state_path"]) for item in saved["states"].values())]
    paths.extend(Path(path) for path in scenario.prior_retirements(project, contract, value, saved))
    return list(dict.fromkeys(paths))
