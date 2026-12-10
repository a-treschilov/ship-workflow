"""Validate the frozen inputs used to initialize an autonomous repository."""

import hashlib
from pathlib import Path


def validate(descriptor, value, repo, contract_sha256, *, state, require):
    fields = {"schema_version", "run_id", "repo", "contract_sha256", "scope", "source_scope", "excludes"}
    require(isinstance(descriptor, dict) and set(descriptor) == fields and descriptor.get("schema_version") == 1
            and descriptor.get("run_id") == value["run_id"] and descriptor.get("repo") == repo
            and descriptor.get("contract_sha256") == contract_sha256,
            "Autonomous scope descriptor does not bind the contract and repository")
    for key in ("scope", "source_scope", "excludes"):
        items = descriptor[key]
        require(isinstance(items, list), "Autonomous scope descriptor requires path arrays")
        normalized = [state.relative_path(item) for item in items]
        require(len(set(normalized)) == len(normalized), "Autonomous scope descriptor contains duplicate paths")
    return descriptor


def validate_bootstrap(binding, metadata, value, contract_path, repo, descriptor, contract_sha256, *, state, require):
    run = Path(contract_path).parent
    fields = {"schema_version", "project_root", "run_dir", "workflow", "description", "plan_path",
              "source_sha256", "contract_sha256", "scope_descriptors"}
    require(isinstance(binding, dict) and set(binding) == fields and binding.get("schema_version") == 1
            and isinstance(metadata, dict) and metadata.get("schema_version") == 2
            and metadata.get("run_id") == value["run_id"] == run.name and metadata.get("repos") == value["repos"]
            and metadata.get("autonomy_bootstrap_sha256") == state.digest(binding)
            and binding.get("project_root") == str(run.parents[2]) and binding.get("run_dir") == str(run)
            and binding.get("workflow") == value["workflow"] == metadata.get("workflow")
            and binding.get("description") == metadata.get("description")
            and binding.get("contract_sha256") == contract_sha256,
            "Autonomous bootstrap binding differs from the run")
    require(isinstance(binding.get("description"), str) and isinstance(binding.get("scope_descriptors"), dict)
            and set(binding["scope_descriptors"]) == set(value["repos"])
            and binding["scope_descriptors"].get(repo) == descriptor,
            "Autonomous bootstrap scope differs from the run")
    recorded_authorization = metadata.get("autonomy_bootstrap_authorization")
    recorded_time = metadata.get("autonomy_bootstrap_approved_at")
    if recorded_authorization is not None or recorded_time is not None:
        require(recorded_authorization == value.get("autonomy", {}).get("user_authorization")
                and recorded_time == value.get("autonomy", {}).get("approved_at"),
                "Autonomous bootstrap authorization differs from the contract")
    if value["workflow"] == "ship":
        require(binding.get("plan_path") == value.get("plan_path") == metadata.get("plan_path")
                and binding.get("source_sha256") == value.get("plan_sha256"), "Autonomous bootstrap plan mismatch")
    else:
        require(binding.get("plan_path") is None and binding.get("source_sha256") == hashlib.sha256(
            binding["description"].encode("utf-8")).hexdigest(), "Autonomous bootstrap request mismatch")
    for candidate in value["repos"]:
        validate(binding["scope_descriptors"][candidate], value, candidate, contract_sha256, state=state, require=require)
    return binding
