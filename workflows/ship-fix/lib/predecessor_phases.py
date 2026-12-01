"""Audit predecessor phase envelopes against recorded lifecycle history."""

from typing import Any, Callable, NamedTuple


class PredecessorPhaseContext(NamedTuple):
    contract_hash: Any
    histories: Any
    matched_repairs: Any
    old: Any
    phase_seals: Any
    phases: Any
    recovered_phases: Any
    repo: Any
    scope_states: Any
    source: Any


class PredecessorPhaseAccess(NamedTuple):
    absolute_file: Callable[..., Any]
    applied_findings: Callable[..., Any]
    bound: Callable[..., Any]
    checked_slice_schedule: Callable[..., Any]
    event_manifest: Callable[..., Any]
    guarded_load: Callable[..., Any]
    guarded_resolve: Callable[..., Any]
    guarded_sha: Callable[..., Any]
    in_scope: Callable[..., Any]
    manifest: Callable[..., Any]
    repo_read_excludes: Callable[..., Any]
    require: Callable[..., Any]
    run_local_evidence_path: Callable[..., Any]
    source_names: Callable[..., Any]
    timestamp: Callable[..., Any]
    validate_repo_finding_freshness: Callable[..., Any]
    validate_repo_partial_retry: Callable[..., Any]
    state: Any
    version: int


class PhaseBoundary(NamedTuple):
    phase_id: str
    phase: Any
    start_path: Any
    start: Any
    end: Any
    phase_slice: Any
    latest: Any


class PredecessorPhaseAudit:
    """Reconcile a predecessor phase with its charged state and source evidence."""

    def __init__(self, context, access):
        self.context = context
        self.access = access

    def audit(self, phase_id, phase):
        """Validate the common envelope, then audit any repair phase."""
        histories = self.context.histories
        old = self.context.old
        phase_seals = self.context.phase_seals
        scope_states = self.context.scope_states
        require = self.access.require
        timestamp = self.access.timestamp
        VERSION = self.access.version
        require(
            "phase-start" in phase and "phase-end" in phase,
            f"Predecessor phase {phase_id} has an open work phase",
        )
        start_path, start = phase["phase-start"]
        _, end = phase["phase-end"]
        require(
            not (
                start.get("phase") == "implement"
                and start.get("action") in {"review-fix", "plan-gap", "gate-fix"}
            ),
            "Conflicting predecessor phase action",
        )
        require(
            start.get("schema_version") == VERSION
            and start.get("run_id") == old.get("run_id")
            and start.get("workflow") == old.get("workflow")
            and end.get("schema_version") == VERSION
            and end.get("status") in {"passed", "failed", "blocked", "interrupted"}
            and end.get("start_sha256") == phase_seals[str(start_path)]
            and all(
                start.get(key) == end.get(key)
                for key in ("run_id", "workflow", "repo", "phase", "phase_id", "slice_id", "session_id")
            )
            and timestamp(start.get("at")) <= timestamp(end.get("at")),
            "Invalid predecessor phase pair",
        )
        phase_slice = start.get("slice_id")
        latest = scope_states.get(phase_slice)
        if latest is None and phase_slice is not None:
            slice_events = histories(phase_slice)
            latest = slice_events[-1][2] if slice_events else None
        require(
            latest is not None and timestamp(end["at"]) <= timestamp(latest.get("at")),
            "Predecessor work has not been recorded in lifecycle history",
        )
        if start["phase"] in {"review-fix", "gate-fix"}:
            boundary = PhaseBoundary(phase_id, phase, start_path, start, end, phase_slice, latest)
            return self._audit_repair(boundary)

    def _audit_repair(self, boundary):
        """Reconcile a repair phase with its recorded or interrupted lifecycle state."""
        phase_id = boundary.phase_id
        phase = boundary.phase
        start_path = boundary.start_path
        start = boundary.start
        end = boundary.end
        phase_slice = boundary.phase_slice
        contract_hash = self.context.contract_hash
        histories = self.context.histories
        matched_repairs = self.context.matched_repairs
        old = self.context.old
        phases = self.context.phases
        recovered_phases = self.context.recovered_phases
        repo = self.context.repo
        source = self.context.source
        absolute_file = self.access.absolute_file
        applied_findings = self.access.applied_findings
        bound = self.access.bound
        event_manifest = self.access.event_manifest
        guarded_load = self.access.guarded_load
        guarded_resolve = self.access.guarded_resolve
        guarded_sha = self.access.guarded_sha
        manifest = self.access.manifest
        repo_read_excludes = self.access.repo_read_excludes
        require = self.access.require
        run_local_evidence_path = self.access.run_local_evidence_path
        timestamp = self.access.timestamp
        validate_repo_finding_freshness = self.access.validate_repo_finding_freshness
        validate_repo_partial_retry = self.access.validate_repo_partial_retry
        state = self.access.state
        if phase_id in recovered_phases:
            return
        legacy_run_scope = (
            start.get("repo") is None
            and len(old["repos"]) == 1
            and start.get("repair_source") is None
            and end.get("repair_source") is None
        )
        require(
            start.get("repo") == repo or legacy_run_scope,
            f"Predecessor repair phase {start['phase_id']} has invalid repo",
        )
        events = histories(phase_slice)
        if phase_slice is None:
            recovered = []
            for index, (_, _, event) in enumerate(events):
                if not event.get("repo_repair_recovery_path"):
                    continue
                declaration = guarded_load(event["repo_repair_recovery_path"], old)
                included = declaration.get("kind") == "ship-repo-partial-retry-continuation-v1" and str(
                    guarded_resolve(start_path, old)
                ) in declaration.get("artifact_hashes", {})
                if (
                    event.get("repair_phase_id") == phase_id
                    or declaration.get("phase_id") == phase_id
                    or included
                ):
                    recovered.append((index, event))
            if recovered:
                require(len(recovered) == 1, "Repo partial repair phase reused")
                index, event = recovered[0]
                require(index >= 2, "Repo partial repair lacks predecessor states")
                paths, author, record = validate_repo_partial_retry(
                    source,
                    old,
                    repo,
                    events[:index],
                    event["repo_repair_recovery_path"],
                    event["repair_phase_id"],
                    event_manifest(old, repo, event),
                    event.get("applied_path"),
                    historical=True,
                    settled_at=event["at"],
                )
                require(
                    event.get("current_author_agent_id") == author
                    and set(paths) <= event.get("artifact_hashes", {}).keys(),
                    "Repo partial repair evidence is not sealed",
                )
                applied, proofs = applied_findings(
                    old,
                    repo,
                    event.get("applied_path"),
                    events[index - 1][2]["review_path"],
                    event_manifest(old, repo, event),
                    historical_seals=event.get("artifact_hashes", {}),
                )
                require(
                    set(record["finding_ids"]) <= {item["id"] for item in applied["applied"]}
                    and set(proofs) <= event.get("artifact_hashes", {}).keys(),
                    "Repo partial repair finding proof is missing",
                )
                observations = validate_repo_finding_freshness(
                    old,
                    applied,
                    source.parent / "telemetry" / f"{event['repair_phase_id']}-start.json",
                    event["at"],
                    historical=True,
                )
                require(
                    set(observations) <= event.get("artifact_hashes", {}).keys(),
                    "Repo partial repair observation is not sealed",
                )
                matched_repairs.add((phase_slice, index))
                return
        integration = start.get("action") == "integration-fix"
        require(
            not integration or (phase_slice is not None and start["phase"] == "review-fix"),
            f"Predecessor repair phase {start['phase_id']} needs a slice for integration",
        )
        actions = (
            {"integration-fix"}
            if integration
            else {"gate-fix"}
            if start["phase"] == "gate-fix"
            else {"review-fix", "plan-gap"}
        )
        for field in (
            "action",
            "previous_state_path",
            "previous_state_sha256",
            "round",
            "attempt",
            "capsule_path",
        ):
            require(start.get(field) == end.get(field), "Predecessor repair phase boundary mismatch")
        for field in ("tool_use_id", "request_id"):
            require(
                start.get(field) is None or end.get(field) is None or start[field] == end[field],
                f"Predecessor repair phase {start['phase_id']} has conflicting {field}",
            )
        matches = []
        for index, (_, _, event) in enumerate(events):
            if not index or event.get("status") != "edited-unverified" or event.get("action") not in actions:
                continue
            identifier = event.get("repair_phase_id")
            if identifier is not None and identifier != start["phase_id"]:
                continue
            previous = events[index - 1][2]
            if (
                timestamp(previous.get("at"))
                <= timestamp(start.get("at"))
                <= timestamp(end.get("at"))
                <= timestamp(event.get("at"))
            ):
                matches.append((index, event))
        if not matches and end["status"] != "passed":
            self._audit_interrupted(boundary, events, actions, legacy_run_scope)
            return
        require(
            len(matches) == 1,
            f"Predecessor repair phase {start['phase_id']} is missing from lifecycle history",
        )
        index, event = matches[0]
        key = (phase_slice, index)
        require(key not in matched_repairs, "Multiple repair phases claim the same lifecycle state")
        for field in ("action", "previous_state_path", "previous_state_sha256", "round", "attempt"):
            require(start.get(field) == end.get(field), "Predecessor repair phase boundary mismatch")
        if start.get("action") is not None:
            require(event.get("action") == start["action"], "Predecessor repair phase action mismatch")
        if start.get("previous_state_path") is not None:
            require(
                absolute_file(start["previous_state_path"], old).resolve() == events[index - 1][1].resolve()
                and start.get("previous_state_sha256") == guarded_sha(events[index - 1][1], old),
                "Predecessor repair phase binding mismatch",
            )
        previous = events[index - 1][2]
        expected_author = (
            previous.get("author_agent_id")
            if phase_slice is not None
            else previous.get("current_author_agent_id") or previous.get("original_agent_id")
        )
        if start.get("agent_id") is not None and expected_author is not None:
            require(
                start["agent_id"] == expected_author,
                f"Predecessor repair phase {start['phase_id']} has invalid author",
            )
        if (
            start.get("agent_id") is not None
            and end.get("agent_id") is not None
            and not start.get("capsule_path")
        ):
            require(
                start["agent_id"] == end["agent_id"],
                f"Predecessor repair phase {start['phase_id']} has conflicting authors",
            )
        if integration:
            checkpoint_path = run_local_evidence_path(
                start.get("checkpoint_path"), source.parent, old, "Integration checkpoint"
            )
            require(
                start.get("checkpoint_path") == end.get("checkpoint_path") == event.get("integration_path")
                and event.get("repair_phase_id") == start["phase_id"]
                and event.get("artifact_hashes", {}).get(str(checkpoint_path))
                == guarded_sha(checkpoint_path, old)
                and event.get("author_agent_id") == end.get("agent_id"),
                f"Predecessor repair phase {start['phase_id']} lacks an integration checkpoint binding",
            )
            checkpoint = guarded_load(checkpoint_path, old)
            bound(old, repo, checkpoint)
            checkpoint_source = run_local_evidence_path(
                checkpoint.get("start_manifest"), source.parent, old, "Integration checkpoint source"
            )
            require(
                checkpoint.get("slice_id") == phase_slice
                and checkpoint.get("previous_state_sha256") == start.get("previous_state_sha256")
                and checkpoint.get("start_manifest_sha256") == guarded_sha(checkpoint_source, old)
                and event.get("artifact_hashes", {}).get(str(checkpoint_source))
                == guarded_sha(checkpoint_source, old),
                f"Predecessor repair phase {start['phase_id']} has invalid integration source binding",
            )
        end_source = end.get("repair_source")
        require(
            (start.get("repair_source") is None) == (end_source is None),
            f"Predecessor repair phase {start['phase_id']} has only one source boundary",
        )
        if end_source is not None:
            capture = end_source.get("manifest") if isinstance(end_source, dict) else None
            start_source = start.get("repair_source")
            start_capture = start_source.get("manifest") if isinstance(start_source, dict) else None
            require(
                isinstance(capture, dict)
                and all(key in capture for key in ("repo_path", "head", "files", "fingerprint"))
                and capture["fingerprint"]
                == state.digest({key: capture[key] for key in ("repo_path", "head", "files")})
                and isinstance(start_capture, dict)
                and all(key in start_capture for key in ("repo_path", "head", "files", "fingerprint"))
                and start_capture["fingerprint"]
                == state.digest({key: start_capture[key] for key in ("repo_path", "head", "files")})
                and start_source.get("contract_sha256") == contract_hash
                and end_source.get("contract_sha256") == contract_hash
                and timestamp(start["at"])
                <= timestamp(start_source.get("observed_at"))
                <= timestamp(end["at"])
                and timestamp(end["at"]) <= timestamp(end_source.get("observed_at")) <= timestamp(event["at"])
                and state.same_source(
                    capture, event_manifest(old, repo, event), repo_read_excludes(old, repo)
                ),
                f"Predecessor repair phase {start['phase_id']} result source does not match lifecycle",
            )
            previous_phases = [
                other
                for other in phases.values()
                if other is not phase
                and "phase-start" in other
                and "phase-end" in other
                and other["phase-start"][1].get("repo") == repo
                and other["phase-start"][1].get("slice_id") == phase_slice
                and other["phase-start"][1].get("previous_state_path") == start.get("previous_state_path")
                and other["phase-start"][1].get("action") == start.get("action")
                and timestamp(other["phase-start"][1]["at"]) < timestamp(start["at"])
            ]
            prior_source = (
                manifest(old, repo, checkpoint_source) if integration else event_manifest(old, repo, previous)
            )
            if previous_phases:
                prior_phase = max(previous_phases, key=lambda item: timestamp(item["phase-start"][1]["at"]))
                prior_end = prior_phase["phase-end"][1]
                prior_source = prior_end.get("repair_source", {}).get("manifest")
                references = start.get("prior_repair_boundaries", {})
                require(
                    isinstance(references, dict)
                    and all(
                        any(
                            guarded_resolve(path, old) == guarded_resolve(boundary[0], old)
                            and digest == guarded_sha(boundary[0], old)
                            for path, digest in references.items()
                        )
                        for boundary in (prior_phase["phase-start"], prior_phase["phase-end"])
                    )
                    and timestamp(prior_end["at"]) <= timestamp(start["at"]),
                    f"Predecessor repair phase {start['phase_id']} lacks previous phase binding",
                )
            require(
                isinstance(prior_source, dict)
                and state.same_source(prior_source, start_capture, repo_read_excludes(old, repo)),
                f"Predecessor repair phase {start['phase_id']} starts from unrecorded source",
            )
        counter = "gate_fix_count" if event["action"] == "gate-fix" else "review_fix_count"
        require(
            event.get(counter, 0) == previous.get(counter, 0) + (0 if integration else 1),
            "Predecessor repair phase counter mismatch",
        )
        if start.get("attempt") is not None:
            require(
                start["attempt"] == previous.get("gate_fix_count", 0) + 1,
                "Predecessor repair phase attempt mismatch",
            )
        if start.get("round") is not None and not integration:
            require(
                start["round"] == previous.get("latest_review_round", 0),
                "Predecessor repair phase round mismatch",
            )
        matched_repairs.add(key)

    def _audit_interrupted(self, boundary, events, actions, legacy_run_scope):
        """Validate the source and retry chain of an interrupted predecessor repair."""
        phase = boundary.phase
        start_path = boundary.start_path
        start = boundary.start
        end = boundary.end
        phase_slice = boundary.phase_slice
        latest = boundary.latest
        contract_hash = self.context.contract_hash
        old = self.context.old
        phases = self.context.phases
        repo = self.context.repo
        source = self.context.source
        absolute_file = self.access.absolute_file
        bound = self.access.bound
        checked_slice_schedule = self.access.checked_slice_schedule
        event_manifest = self.access.event_manifest
        guarded_load = self.access.guarded_load
        guarded_resolve = self.access.guarded_resolve
        guarded_sha = self.access.guarded_sha
        in_scope = self.access.in_scope
        manifest = self.access.manifest
        repo_read_excludes = self.access.repo_read_excludes
        require = self.access.require
        run_local_evidence_path = self.access.run_local_evidence_path
        source_names = self.access.source_names
        timestamp = self.access.timestamp
        state = self.access.state
        require(
            not legacy_run_scope,
            f"Predecessor repair phase {start['phase_id']} lacks repo-bound source evidence",
        )
        anchor = [
            (path, event)
            for _, path, event in events
            if start.get("previous_state_path")
            and guarded_resolve(path, old) == guarded_resolve(start["previous_state_path"], old)
        ]
        require(
            len(anchor) == 1 and guarded_sha(anchor[0][0], old) == start.get("previous_state_sha256"),
            f"Predecessor repair phase {start['phase_id']} has invalid predecessor state",
        )
        previous = anchor[0][1]
        author = (
            previous.get("author_agent_id")
            if phase_slice is not None
            else previous.get("current_author_agent_id") or previous.get("original_agent_id")
        )
        require(
            start.get("agent_id") == author and bool(author),
            f"Predecessor repair phase {start['phase_id']} has invalid author",
        )
        if end.get("agent_id") is not None and end.get("agent_id") != author:
            capsule_path = run_local_evidence_path(
                start.get("capsule_path"), source.parent, old, "Partial repair capsule"
            )
            capsule = guarded_load(capsule_path, old)
            bound(old, repo, capsule)
            capsule_manifest_path = run_local_evidence_path(
                capsule.get("manifest_path"), source.parent, old, "Repair capsule manifest"
            )
            capsule_manifest = manifest(old, repo, capsule_manifest_path)
            require(
                old.get("author_rotation") == "capsule"
                and capsule.get("written_by") == author
                and capsule.get("source_fingerprint") == previous.get("source_fingerprint")
                and capsule_manifest["fingerprint"] == capsule.get("source_fingerprint")
                and start.get("capsule_sha256") == guarded_sha(capsule_path, old)
                and end.get("capsule_sha256") == start.get("capsule_sha256")
                and start.get("capsule_manifest_sha256") == guarded_sha(capsule_manifest_path, old)
                and end.get("capsule_manifest_sha256") == start.get("capsule_manifest_sha256")
                and (phase_slice is None or capsule.get("slice_id") == phase_slice),
                f"Predecessor repair phase {start['phase_id']} has invalid author handoff",
            )
        if start.get("capsule_path"):
            require(
                end.get("agent_id") is not None and end.get("agent_id") != author,
                f"Predecessor repair phase {start['phase_id']} has invalid fresh author",
            )
        repair_author = end.get("agent_id") or author
        require(
            timestamp(previous["at"]) <= timestamp(start["at"]),
            f"Predecessor repair phase {start['phase_id']} has invalid predecessor timestamp",
        )
        action = start.get("action")
        require(action in actions, f"Predecessor repair phase {start['phase_id']} has invalid action")
        if action == "gate-fix":
            require(
                start.get("attempt") == previous.get("gate_fix_count", 0) + 1,
                f"Predecessor repair phase {start['phase_id']} has invalid attempt",
            )
        else:
            require(
                start.get("round") == previous.get("latest_review_round", 0),
                f"Predecessor repair phase {start['phase_id']} has invalid round",
            )
        snapshots = [boundary.get("repair_source") for boundary in (start, end)]
        for boundary, snapshot in zip((start, end), snapshots):
            require(
                isinstance(snapshot, dict)
                and snapshot.get("contract_sha256") == contract_hash
                and isinstance(snapshot.get("manifest"), dict),
                f"Predecessor repair phase {start['phase_id']} lacks source evidence",
            )
            capture = snapshot["manifest"]
            require(
                all(key in capture for key in ("repo_path", "head", "files", "fingerprint"))
                and capture["fingerprint"]
                == state.digest({key: capture[key] for key in ("repo_path", "head", "files")})
                and capture["repo_path"] == str(guarded_resolve(old["repo_paths"][repo], old))
                and timestamp(boundary["at"])
                <= timestamp(snapshot.get("observed_at"))
                <= timestamp(latest["at"]),
                f"Predecessor repair phase {start['phase_id']} has invalid source evidence",
            )
        require(
            timestamp(snapshots[0]["observed_at"])
            <= timestamp(end["at"])
            <= timestamp(snapshots[1]["observed_at"]),
            f"Predecessor repair phase {start['phase_id']} has invalid capture order",
        )
        if phase_slice is not None and snapshots[0]["manifest"]["head"] is None:
            schedule, _ = checked_slice_schedule(old, repo, old["slice_schedules"][repo]["path"])
            item = next((entry for entry in schedule["slices"] if entry["id"] == phase_slice), None)
            require(
                item is not None
                and all(snapshot.get("scope_coverage") == item["write_scope"] for snapshot in snapshots),
                f"Predecessor repair phase {start['phase_id']} has incomplete source coverage",
            )
        candidates = []
        for other in phases.values():
            if "phase-start" not in other or "phase-end" not in other or other is phase:
                continue
            other_start = other["phase-start"][1]
            if (
                other_start.get("repo") == repo
                and other_start.get("slice_id") == phase_slice
                and other_start.get("previous_state_path") == start.get("previous_state_path")
                and other_start.get("previous_state_sha256") == start.get("previous_state_sha256")
                and other_start.get("action") == action
            ):
                candidates.append(other)
        before = [
            other for other in candidates if timestamp(other["phase-start"][1]["at"]) < timestamp(start["at"])
        ]
        after = [
            other for other in candidates if timestamp(other["phase-start"][1]["at"]) > timestamp(start["at"])
        ]
        names = repo_read_excludes(old, repo)
        if before:
            prior = max(before, key=lambda other: timestamp(other["phase-start"][1]["at"]))
            prior_end = prior["phase-end"][1]
            prior_capture = prior_end.get("repair_source", {}).get("manifest")
            require(
                timestamp(prior_end["at"]) <= timestamp(start["at"])
                and isinstance(prior_capture, dict)
                and state.same_source(prior_capture, snapshots[0]["manifest"], names),
                f"Predecessor repair phase {start['phase_id']} has a source evidence gap",
            )
        else:
            require(
                state.same_source(event_manifest(old, repo, previous), snapshots[0]["manifest"], names),
                f"Predecessor repair phase {start['phase_id']} differs from predecessor source",
            )
        require(after, f"Predecessor repair phase {start['phase_id']} has no recorded retry")
        following = min(after, key=lambda other: timestamp(other["phase-start"][1]["at"]))
        following_start = following["phase-start"][1]
        for other in phases.values():
            if other is phase or other is following or "phase-start" not in other or "phase-end" not in other:
                continue
            other_start, other_end = other["phase-start"][1], other["phase-end"][1]
            if other_start.get("phase") not in {"implement", "review-fix", "gate-fix"}:
                continue
            following_end = following["phase-end"][1]
            require(
                timestamp(other_end.get("repair_source", {}).get("observed_at", other_end["at"]))
                <= timestamp(start["at"])
                or timestamp(other_start["at"])
                >= timestamp(following_end.get("repair_source", {}).get("observed_at", following_end["at"])),
                f"Predecessor repair phase {start['phase_id']} overlaps another writer",
            )
        following_capture = following_start.get("repair_source", {}).get("manifest")
        references = following_start.get("prior_repair_boundaries", {})
        require(
            timestamp(snapshots[1]["observed_at"]) <= timestamp(following_start["at"])
            and isinstance(following_capture, dict)
            and state.same_source(snapshots[1]["manifest"], following_capture, names)
            and isinstance(references, dict)
            and all(
                any(
                    guarded_resolve(path, old) == guarded_resolve(boundary, old)
                    and digest == guarded_sha(boundary, old)
                    for path, digest in references.items()
                )
                for boundary in (start_path, phase["phase-end"][0])
            ),
            f"Predecessor repair phase {start['phase_id']} has unaccounted partial changes or retry gap",
        )
        if not state.same_source(snapshots[0]["manifest"], snapshots[1]["manifest"], names):
            recovery_path = run_local_evidence_path(
                following_start.get("repair_recovery_path"), source.parent, old, "Partial repair recovery"
            )
            recovery = guarded_load(recovery_path, old)
            bound(old, repo, recovery)
            require(
                recovery.get("kind") == "ship-partial-repair-recovery-v1"
                and end.get("end_reason") in {"context", "api-error", "user-stop", "timeout", "unknown"}
                and recovery.get("slice_id") == phase_slice
                and recovery.get("action") == action
                and recovery.get("phase_id") == start["phase_id"]
                and recovery.get("start_sha256") == guarded_sha(start_path, old)
                and recovery.get("end_sha256") == guarded_sha(phase["phase-end"][0], old)
                and recovery.get("before_fingerprint") == snapshots[0]["manifest"]["fingerprint"]
                and recovery.get("partial_fingerprint") == snapshots[1]["manifest"]["fingerprint"]
                and recovery.get("author_agent_id") == repair_author
                and recovery.get("retry_phase_id") == following_start["phase_id"]
                and following_start.get("repair_recovery_sha256") == guarded_sha(recovery_path, old)
                and timestamp(end["at"]) <= timestamp(recovery.get("at")) <= timestamp(following_start["at"]),
                f"Predecessor repair phase {start['phase_id']} has invalid partial recovery evidence",
            )
            changed = source_names(old, repo).changed(snapshots[0]["manifest"], snapshots[1]["manifest"])
            declared = recovery.get("changed_paths")
            require(
                isinstance(declared, list) and declared and source_names(old, repo).keys(declared) == changed,
                "Partial repair recovery paths do not match source changes",
            )
            require(
                phase_slice is not None and action == "review-fix",
                "Partial repair recovery requires slice review-fix",
            )
            schedule, _ = checked_slice_schedule(old, repo, old["slice_schedules"][repo]["path"])
            item = next((entry for entry in schedule["slices"] if entry["id"] == phase_slice), None)
            require(
                item is not None
                and all(in_scope(path, item["write_scope"], source_names(old, repo)) for path in declared),
                "Partial repair recovery changed files outside slice scope",
            )
            state.text(recovery.get("remaining_work"), "partial repair remaining work")
            finding_ids = recovery.get("finding_ids")
            require(
                phase_slice is not None
                and action == "review-fix"
                and isinstance(finding_ids, list)
                and finding_ids
                and len(set(finding_ids)) == len(finding_ids),
                "Partial repair recovery needs slice finding IDs",
            )
            checkpoint_path = run_local_evidence_path(
                end.get("checkpoint_path"), source.parent, old, "Partial repair checkpoint"
            )
            checkpoint = guarded_load(checkpoint_path, old)
            bound(old, repo, checkpoint)
            require(
                guarded_resolve(checkpoint_path, old).is_relative_to(guarded_resolve(source.parent, old))
                and end.get("checkpoint_sha256") == guarded_sha(checkpoint_path, old)
                and checkpoint.get("kind") == "ship-partial-repair-checkpoint-v1"
                and checkpoint.get("slice_id") == phase_slice
                and checkpoint.get("phase_id") == start["phase_id"]
                and checkpoint.get("start_sha256") == guarded_sha(start_path, old)
                and checkpoint.get("author_agent_id") == repair_author
                and checkpoint.get("previous_state_sha256") == start.get("previous_state_sha256")
                and checkpoint.get("source_fingerprint") == snapshots[1]["manifest"]["fingerprint"]
                and checkpoint.get("status") == end["status"]
                and checkpoint.get("completed") == []
                and timestamp(start["at"]) <= timestamp(checkpoint.get("at")) <= timestamp(end["at"])
                and set(finding_ids)
                <= {
                    entry.get("id")
                    for entry in checkpoint.get("unfinished", [])
                    if isinstance(entry.get("reason"), str) and entry["reason"].strip()
                },
                "Partial repair checkpoint does not establish unfinished findings",
            )
            retry_ids = {other["phase-start"][1]["phase_id"] for other in after}
            recovered = [
                event
                for _, _, event in events
                if event.get("status") == "edited-unverified" and event.get("repair_phase_id") in retry_ids
            ]
            require(len(recovered) == 1, "Partial repair retry lacks a charged lifecycle state")
            recorded = recovered[0]
            require(
                all(
                    any(
                        guarded_resolve(path, old) == guarded_resolve(artifact, old)
                        and digest == guarded_sha(artifact, old)
                        for path, digest in recorded.get("artifact_hashes", {}).items()
                    )
                    for artifact in (recovery_path, checkpoint_path)
                ),
                "Partial repair recovery evidence is not sealed",
            )
            result = guarded_load(absolute_file(recorded.get("applied_path"), old), old)
            applied = {entry.get("id") for entry in result.get("applied", []) if entry.get("evidence_paths")}
            require(set(finding_ids) <= applied, "Partial repair findings lack confirmed recovery")
        sealed = any(
            all(
                any(
                    guarded_resolve(path, old) == guarded_resolve(boundary, old)
                    and digest == guarded_sha(boundary, old)
                    for path, digest in event.get("artifact_hashes", {}).items()
                )
                for boundary in (start_path, phase["phase-end"][0])
            )
            for _, _, event in events
        )
        require(sealed, f"Predecessor repair phase {start['phase_id']} boundaries are not sealed in history")
        return
