"""Validate evidence and reconciliation for legacy repair histories."""

from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
import hashlib
import json
import re
import subprocess
from typing import Any, NamedTuple


class LegacyRecoveryAccess(NamedTuple):
    absolute_file: Any
    bound: Any
    checked_slice_schedule: Any
    event_manifest: Any
    guarded_bytes: Any
    guarded_load: Any
    guarded_resolve: Any
    guarded_sha: Any
    in_scope: Any
    legacy_amended_scope: Any
    legacy_file_version: Any
    legacy_host_observation: Any
    legacy_observed_versions: Any
    legacy_repair_author: Any
    legacy_settlement_observation: Any
    manifest: Any
    require: Any
    run_local_evidence_path: Any
    scope_amendment: Any
    source_names: Any
    state: Any
    timestamp: Any
    verify_legacy_host_signature: Any


def legacy_repair_evidence(value, references, checked_inputs=None, *, verify_observations=False, access):
    """Read recovery declarations. The declarations themselves cannot certify observations."""
    absolute_file = access.absolute_file
    guarded_bytes = access.guarded_bytes
    guarded_sha = access.guarded_sha
    require = access.require
    records = {}
    for reference in references:
        require(isinstance(reference, dict) and set(reference) == {"path", "sha256", "allowed_signers"},
                "Invalid legacy repair evidence reference")
        path = absolute_file(reference["path"], value)
        data = guarded_bytes(path, value)
        digest = hashlib.sha256(data).hexdigest()
        require(digest == reference["sha256"], f"Legacy repair evidence SHA-256 mismatch: {path}")
        record = json.loads(data)
        require(isinstance(record, dict) and record.get("kind") == "ship-legacy-repair-recovery-v1",
                f"Invalid legacy repair evidence: {path}")
        signers = reference["allowed_signers"]
        require(isinstance(signers, dict) and set(signers) == {"path", "sha256"},
                "Legacy repair evidence needs a separately trusted allowed-signers file")
        if verify_observations:
            signer_path = absolute_file(signers["path"], value)
            require(guarded_sha(signer_path, value) == signers["sha256"],
                    f"Legacy repair allowed-signers SHA-256 mismatch: {signer_path}")
            observations = [attempt["host_observation"] for attempt in record["attempts"]]
            if record.get("settlement_observation") is not None:
                observations.append(record["settlement_observation"])
            for observation in observations:
                journal = absolute_file(observation["path"], value)
                require(guarded_sha(journal, value) == observation["sha256"],
                        f"Legacy host observation SHA-256 mismatch: {journal}")
                signature = absolute_file(observation["signature_path"], value)
                require(guarded_sha(signature, value) == observation["signature_sha256"],
                        f"Legacy host signature SHA-256 mismatch: {signature}")
        if checked_inputs is not None:
            require(checked_inputs.setdefault(str(path), digest) == digest, "Conflicting legacy repair evidence")
        require(str(path) not in records or records[str(path)][0] == digest, "Conflicting legacy repair approvals")
        records[str(path)] = (digest, record, signers)
    return records


def legacy_file_version(version, *, access):
    return isinstance(version, dict) and (
        version == {"kind": "missing"} or
        (set(version) == {"kind", "target"} and version["kind"] == "symlink" and isinstance(version["target"], str)) or
        (set(version) == {"kind", "sha256", "execute_bits"} and version["kind"] == "file"
         and isinstance(version["sha256"], str) and re.fullmatch(r"[0-9a-f]{64}", version["sha256"])
         and type(version["execute_bits"]) is int and version["execute_bits"] & ~0o111 == 0))


def legacy_observed_versions(observation, anchor, names, *, access):
    legacy_file_version = access.legacy_file_version
    require = access.require
    state = access.state
    require(isinstance(observation, dict) and isinstance(observation.get("files"), dict)
            and observation.get("repo_path") == anchor["repo_path"] and "head" in observation
            and observation["head"] == anchor["head"],
            "legacy observation has a different source root or HEAD")
    payload = {key: observation[key] for key in ("repo_path", "head", "files")}
    require(observation.get("fingerprint") == state.digest(payload), "legacy observation fingerprint mismatch")
    files = names.files(observation["files"])
    require(len(files) == len(observation["files"]) and all(legacy_file_version(version) for version in files.values()),
            "legacy observation contains ambiguous paths or invalid file versions")
    return {path: version for path, version in files.items() if version != {"kind": "missing"}}


def verify_legacy_host_signature(old, data, recorder, reference, signers, checked_inputs, *, access):
    """Verify recorder provenance through an independently supplied OpenSSH trust file."""
    guarded_resolve = access.guarded_resolve
    require = access.require
    state = access.state
    require(isinstance(recorder, str) and re.fullmatch(r"[A-Za-z0-9_.@-]+", recorder),
            "legacy observation lacks a recorder identity")
    with ExitStack() as stack:
        handles = []
        for path, expected in ((signers["path"], signers["sha256"]),
                               (reference["signature_path"], reference["signature_sha256"])):
            guarded = guarded_resolve(path, old)
            handle = stack.enter_context(state.capture_open(guarded))
            require(hashlib.file_digest(handle, "sha256").hexdigest() == expected,
                    f"legacy host signature or allowed-signers SHA-256 mismatch: {guarded}")
            handle.seek(0)
            handles.append((guarded, handle, expected))
        allow_fd, sig_fd = (handle.fileno() for _, handle, _ in handles)
        result = subprocess.run(["ssh-keygen", "-Y", "verify", "-f", f"/dev/fd/{allow_fd}", "-I", recorder,
                                 "-n", "ship-workflow-legacy-repair", "-s", f"/dev/fd/{sig_fd}"], input=data,
                                pass_fds=(allow_fd, sig_fd), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        require(result.returncode == 0, "legacy host observation is not signed by a trusted recorder")
        for path, handle, expected in handles:
            handle.seek(0)
            require(hashlib.file_digest(handle, "sha256").hexdigest() == expected,
                    f"legacy host signature input changed during verification: {path}")
            checked_inputs[str(path)] = expected


def legacy_host_observation(old, repo, root, declaration, pair, history_seals, signers, checked_inputs, *, access):
    bound = access.bound
    guarded_bytes = access.guarded_bytes
    guarded_resolve = access.guarded_resolve
    require = access.require
    run_local_evidence_path = access.run_local_evidence_path
    verify_legacy_host_signature = access.verify_legacy_host_signature
    _, start = pair["phase-start"]
    end_path, end = pair["phase-end"]
    reference = declaration.get("host_observation")
    require(isinstance(reference, dict) and set(reference) == {"path", "sha256", "signature_path", "signature_sha256"},
            "missing independently recorded host observation")
    path = run_local_evidence_path(reference["path"], root, old, "Legacy host observation")
    digest = reference["sha256"]
    # The predecessor must have sealed the observation, or a lifecycle event must
    # have sealed the phase-end that binds it. Approval of the recovery is not proof.
    checkpoint_bound = (end.get("checkpoint_path") == str(path) and end.get("checkpoint_sha256") == digest
                        and history_seals.get(guarded_resolve(end_path, old)) == declaration["end_sha256"])
    require(digest is not None and
            (history_seals.get(guarded_resolve(path, old)) == digest or checkpoint_bound),
            "host observation lacks an original lifecycle seal")
    data = guarded_bytes(path, old)
    require(hashlib.sha256(data).hexdigest() == digest, "sealed host observation SHA-256 mismatch")
    observation = json.loads(data)
    bound(old, repo, observation)
    require(observation.get("kind") == "ship-host-repair-observation-v1"
            and observation.get("phase_id") == start["phase_id"]
            and observation.get("slice_id") == start.get("slice_id")
            and observation.get("start_sha256") == declaration["start_sha256"]
            and observation.get("previous_state_sha256") == start["previous_state_sha256"]
            and observation.get("phase_status") == end["status"],
            "sealed host observation does not describe this dispatch and phase result")
    verify_legacy_host_signature(old, data, observation.get("recorder"), reference, signers, checked_inputs)
    checked_inputs[str(path)] = digest
    return observation


def legacy_settlement_observation(record, old, repo, terminal, accounted, accounted_hash, after_at, signers, checked_inputs, *, access):
    """Close the writer audit between the last phase and the charged state."""
    absolute_file = access.absolute_file
    bound = access.bound
    guarded_bytes = access.guarded_bytes
    require = access.require
    timestamp = access.timestamp
    verify_legacy_host_signature = access.verify_legacy_host_signature
    reference = record.get("settlement_observation")
    require(isinstance(reference, dict) and set(reference) == {"path", "sha256", "signature_path", "signature_sha256"},
            "legacy recovery lacks signed observations through the charged state")
    path = absolute_file(reference["path"], old)
    data = guarded_bytes(path, old)
    digest = hashlib.sha256(data).hexdigest()
    require(reference["sha256"] == digest, "legacy settlement observation SHA-256 mismatch")
    observation = json.loads(data)
    bound(old, repo, observation)
    require(observation.get("kind") == "ship-host-repair-settlement-v1"
            and observation.get("slice_id") == record.get("slice_id")
            and observation.get("repair_id") == record["repair_id"]
            and observation.get("dispatch_id") == terminal["dispatch_id"]
            and observation.get("phase_id") == terminal["phase_id"]
            and observation.get("end_sha256") == record["attempts"][-1]["end_sha256"]
            and observation.get("state_sha256") == accounted_hash
            and observation.get("source_fingerprint") == accounted["source_fingerprint"]
            and timestamp(observation.get("coverage_from")) == after_at
            and timestamp(observation.get("coverage_through")) == timestamp(accounted["at"])
            and observation.get("complete_write_coverage") is True and observation.get("writes") == [],
            f"Predecessor repair phase {terminal['phase_id']} lacks an observed quiet window through its charged state")
    verify_legacy_host_signature(old, data, observation.get("recorder"), reference, signers, checked_inputs)
    checked_inputs[str(path)] = digest


def legacy_repair_author(old, repo, slice_id, root, current, attempt, checked_inputs, *, access):
    bound = access.bound
    guarded_bytes = access.guarded_bytes
    guarded_sha = access.guarded_sha
    manifest = access.manifest
    require = access.require
    run_local_evidence_path = access.run_local_evidence_path
    state = access.state
    author = attempt.get("actual_author")
    state.text(author, "observed repair author")
    handoff = attempt.get("author_handoff")
    if author == current:
        require(handoff is None, "unexpected author handoff")
        return current
    require(old.get("author_rotation") == "capsule" and isinstance(handoff, dict)
            and handoff.get("from_agent_id") == current and handoff.get("to_agent_id") == author,
            "observed repair author lacks an authorized capsule handoff")
    capsule_path = run_local_evidence_path(handoff.get("capsule_path"), root, old, "Legacy handoff capsule")
    data = guarded_bytes(capsule_path, old)
    digest = hashlib.sha256(data).hexdigest()
    require(digest == handoff.get("capsule_sha256"), "legacy handoff capsule hash mismatch")
    capsule = json.loads(data)
    bound(old, repo, capsule)
    source_path = run_local_evidence_path(capsule.get("manifest_path"), root, old, "Legacy handoff source")
    snapshot = manifest(old, repo, source_path)
    source_hash = guarded_sha(source_path, old)
    require(capsule.get("written_by") == current and capsule.get("slice_id") == slice_id
            and source_hash == handoff.get("manifest_sha256")
            and capsule.get("source_fingerprint") == snapshot["fingerprint"] == attempt["before"]["fingerprint"],
            "legacy handoff does not bind the authorized author and observed start source")
    checked_inputs[str(capsule_path)] = digest
    checked_inputs[str(source_path)] = source_hash
    return author


def legacy_amended_scope(source, old, repo, events, anchor_path, accounted, checked_inputs, *, access):
    """Bind work approved after the anchor and registered by the charged state."""
    guarded_load = access.guarded_load
    guarded_resolve = access.guarded_resolve
    guarded_sha = access.guarded_sha
    manifest = access.manifest
    require = access.require
    run_local_evidence_path = access.run_local_evidence_path
    scope_amendment = access.scope_amendment
    timestamp = access.timestamp
    path = accounted.get("scope_amendment_path")
    if path is None:
        return [], None
    path = run_local_evidence_path(path, source.parent, old, "Legacy repair scope amendment")
    amendment = guarded_load(path, old)
    require(guarded_resolve(amendment.get("previous_state_path"), old) == anchor_path,
            "legacy scope amendment belongs to a different predecessor state")
    digest = guarded_sha(path, old)
    require(accounted.get("artifact_hashes", {}).get(str(path)) == digest,
            "legacy scope amendment lacks a charged history seal")
    additions, artifacts = scope_amendment(source, old, repo, path, events,
                                           manifest(old, repo, accounted["initial_manifest"]))
    for artifact in artifacts:
        checked_inputs[str(artifact)] = guarded_sha(artifact, old)
    return additions, timestamp(amendment.get("approved_at"))


def reconcile_legacy_repair(record, old, repo, source, contract_hash, scopes, phase_pairs, phase_seals, histories, signers, checked_inputs, *, access):
    """Return only the uncharged phases that the approved host observations account for."""
    bound = access.bound
    checked_slice_schedule = access.checked_slice_schedule
    event_manifest = access.event_manifest
    guarded_resolve = access.guarded_resolve
    guarded_sha = access.guarded_sha
    in_scope = access.in_scope
    legacy_amended_scope = access.legacy_amended_scope
    legacy_file_version = access.legacy_file_version
    legacy_host_observation = access.legacy_host_observation
    legacy_observed_versions = access.legacy_observed_versions
    legacy_repair_author = access.legacy_repair_author
    legacy_settlement_observation = access.legacy_settlement_observation
    require = access.require
    source_names = access.source_names
    state = access.state
    timestamp = access.timestamp
    bound(old, repo, record)
    require(guarded_resolve(record.get("contract_path"), old) == source and record.get("contract_sha256") == contract_hash,
            "legacy recovery predecessor contract mismatch")
    slice_id = record.get("slice_id")
    selected = next((scope for scope in scopes if scope["slice_id"] == slice_id), None)
    latest = record.get("latest_state")
    require(selected is not None and isinstance(latest, dict)
            and guarded_resolve(latest.get("path"), old) == Path(selected["state_path"])
            and latest.get("sha256") == selected["state_sha256"],
            "legacy recovery lacks the selected predecessor state binding")
    events = histories(slice_id)
    require(events and selected["state_path"] == str(events[-1][1])
            and guarded_sha(events[-1][1], old) == selected["state_sha256"],
            "legacy recovery predecessor state changed")
    referenced = {}
    for label in ("anchor", "accounted_state"):
        binding = record.get(label)
        if label == "accounted_state" and binding is None:
            continue
        require(isinstance(binding, dict), f"legacy recovery needs a {label} binding")
        expected_path = guarded_resolve(binding.get("path"), old)
        matches = [(index, event) for index, (_, path, event) in enumerate(events)
                   if expected_path == path and binding.get("sha256") == guarded_sha(path, old)]
        require(len(matches) == 1, f"legacy recovery has an invalid {label} binding")
        referenced[label] = matches[0]
    anchor_index, anchor = referenced["anchor"]
    action = record.get("action")
    require(action in {"gate-fix", "plan-gap", "review-fix"} and
            (slice_id is None or action == "review-fix"), "unsupported legacy repair action")
    counter = "gate_fix_count" if action == "gate-fix" else "review_fix_count"
    ordinal = "attempt" if action == "gate-fix" else "round"
    expected_ordinal = anchor.get(counter, 0) + 1 if ordinal == "attempt" else anchor.get("latest_review_round", 0)
    patterns = anchor.get("scope", [])
    approval_time = None
    accounted = referenced.get("accounted_state", (None, {}))[1]
    if (slice_id is None and action == "plan-gap" and accounted.get("scope_amendment_path")
            and accounted["scope_amendment_path"] != anchor.get("scope_amendment_path")):
        additions, approval_time = legacy_amended_scope(source, old, repo, events, events[anchor_index][1],
                                                        accounted, checked_inputs)
        patterns = [*patterns, *additions]
    if slice_id is not None:
        declaration = old["slice_schedules"][repo]
        schedule, _ = checked_slice_schedule(old, repo, declaration["path"])
        patterns = next(entry["write_scope"] for entry in schedule["slices"] if entry["id"] == slice_id)
    require(isinstance(patterns, list) and patterns, "legacy recovery lacks approved repair scope")
    anchor_manifest = event_manifest(old, repo, anchor)
    names = source_names(old, repo)
    exact_scope = names.keys(patterns) if slice_id is None else None
    current_author = (anchor.get("author_agent_id") if slice_id is not None else
                      anchor.get("current_author_agent_id") or anchor.get("original_agent_id"))
    state.text(current_author, "predecessor repair author")
    versions = legacy_observed_versions(anchor_manifest, anchor_manifest, names)
    initial_versions = dict(versions)
    attempts = record.get("attempts")
    require(isinstance(attempts, list) and attempts and all(isinstance(item, dict) for item in attempts),
            "legacy recovery lacks observed attempts")
    standalone = "accounted_state" not in referenced
    require(not standalone or len(attempts) == 1, "legacy recovery lacks a charged lifecycle event")
    state.text(record.get("repair_id"), "observed repair ID")
    last_end = timestamp(anchor["at"])
    first_start = None
    prior_dispatch = None
    snapshots = [(last_end, initial_versions)]
    uncharged = set()
    observed_ids = set()
    dispatches = set()
    prior_handoff = None
    history_seals = {guarded_resolve(path, old): digest for path, digest in events[-1][2].get("artifact_hashes", {}).items()}
    terminal_observation = None
    for index, declaration in enumerate(attempts):
        identifier = declaration.get("phase_id")
        try:
            require(isinstance(identifier, str) and identifier not in observed_ids
                    and identifier in phase_pairs, "missing or duplicate telemetry phase")
            observed_ids.add(identifier)
            pair = phase_pairs[identifier]
            require(set(pair) == {"phase-start", "phase-end"}, "open phase")
            start_path, start = pair["phase-start"]
            end_path, end = pair["phase-end"]
            phase_start, phase_end = timestamp(start["at"]), timestamp(end["at"])
            first_start = phase_start if first_start is None else first_start
            require(approval_time is None or approval_time <= first_start,
                    "legacy scope amendment was approved after the repair started")
            require(last_end <= phase_start <= phase_end <= datetime.now(timezone.utc),
                    "overlapping, future or out-of-order repair phases")
            previous_binding = record["anchor"]
            require(declaration.get("start_sha256") == end.get("start_sha256") == phase_seals[str(start_path)]
                    and declaration.get("end_sha256") == phase_seals[str(end_path)]
                    and all(boundary.get("repo") == repo and boundary.get("slice_id") == slice_id
                            and boundary.get("session_id") == start.get("session_id")
                            and guarded_resolve(boundary.get("previous_state_path"), old) ==
                            guarded_resolve(previous_binding["path"], old)
                            and boundary.get("previous_state_sha256") == previous_binding["sha256"]
                            and boundary.get("action") == action and boundary.get(ordinal) == expected_ordinal
                            and boundary.get("phase") == ("gate-fix" if action == "gate-fix" else "review-fix")
                            for boundary in (start, end)), "missing telemetry or predecessor state binding")
            attempt = legacy_host_observation(old, repo, source.parent, declaration, pair, history_seals,
                                              signers, checked_inputs)
            capsule_path = start.get("capsule_path")
            require(capsule_path == end.get("capsule_path"), "legacy repair telemetry capsule changed at phase-end")
            if capsule_path is not None and not standalone:
                handoff = attempt.get("author_handoff") or prior_handoff
                require(isinstance(handoff, dict) and capsule_path == handoff.get("capsule_path")
                        and all(boundary.get("capsule_sha256") in (None, handoff.get("capsule_sha256"))
                                and boundary.get("capsule_manifest_sha256") in (None, handoff.get("manifest_sha256"))
                                for boundary in (start, end)),
                        "host handoff conflicts with the original telemetry capsule")
            require(attempt.get("complete_write_coverage") is True
                    and timestamp(attempt.get("coverage_from")) == last_end
                    and timestamp(attempt.get("coverage_through")) == phase_end,
                    "host observation does not cover the entire repair phase and preceding gap")
            final = index + 1 == len(attempts)
            outcome = "not-started" if standalone else "submitted" if final else "unfinished"
            require(attempt.get("outcome") == outcome
                    and end.get("status") in ({"passed"} if outcome == "submitted"
                                              else {"failed", "blocked", "interrupted"}),
                    "cannot merge a completed repair or omit its charged lifecycle event")
            require(all(boundary.get("repair_source") is None for boundary in (start, end)),
                    "legacy recovery cannot replace native source observations")
            require(attempt.get("repair_id") == record["repair_id"]
                    and "resumes_dispatch_id" in attempt and attempt["resumes_dispatch_id"] == prior_dispatch,
                    "host evidence does not bind a continuation of the same repair")
            dispatch = attempt.get("dispatch_id")
            state.text(dispatch, "observed dispatch ID")
            require(dispatch not in dispatches, "host dispatch is reused")
            dispatches.add(dispatch)
            for field in ("tool_use_id", "request_id", "session_id"):
                require(all(boundary.get(field) in (None, attempt.get(field)) for boundary in (start, end)),
                        f"host evidence lacks {field} correlation")
            author = attempt.get("actual_author")
            changes = attempt.get("writes")
            require(isinstance(changes, list), "missing complete observed write sequence")
            if standalone:
                require("actual_author" in attempt and author is None and not changes
                        and attempt.get("author_handoff") is None,
                        "host evidence does not establish a failed launch without writes")
            before_at, after_at = timestamp(attempt.get("before_at")), timestamp(attempt.get("after_at"))
            require(phase_start <= before_at <= after_at <= phase_end, "invalid source observation times")
            before = legacy_observed_versions(attempt.get("before"), anchor_manifest, names)
            after = legacy_observed_versions(attempt.get("after"), anchor_manifest, names)
            require(before == versions, "observed start source does not match preceding source")
            if not standalone:
                current_author = legacy_repair_author(
                    old, repo, slice_id, source.parent, current_author, attempt, checked_inputs)
                if attempt.get("author_handoff") is not None:
                    prior_handoff = attempt["author_handoff"]
            versions = dict(before)
            for change in changes:
                require(isinstance(change, dict) and change.get("author") == author and
                        change.get("dispatch_id") == dispatch, "unattributed source write")
                at = timestamp(change.get("at"))
                require(before_at <= at <= after_at, "unordered source writes")
                before_at = at
                path = state.relative_path(change.get("path"))
                require(not names.excluded(path, include_ancestors=True),
                        f"observed write intersects read_excludes: {path}")
                key = names.key(path)
                require(key in exact_scope if exact_scope is not None else in_scope(path, patterns, names),
                        f"observed write outside approved scope: {path}")
                require("before" in change and "after" in change and versions.get(key) == change["before"]
                        and (change["after"] is None or
                             (legacy_file_version(change["after"]) and change["after"]["kind"] != "missing")),
                        f"unverified intermediate file version: {path}")
                if change["after"] is None:
                    versions.pop(key, None)
                else:
                    versions[key] = change["after"]
            require(versions == after, "observed writes do not reproduce the end source")
            if outcome != "submitted":
                require(not any(event.get("repair_phase_id") == identifier and
                                event.get("status") == "edited-unverified" for _, _, event in events),
                        "phase already accounts for a separate lifecycle repair")
                uncharged.add(identifier)
            else:
                terminal_observation = attempt
            last_end, prior_dispatch = phase_end, dispatch
            snapshots.append((last_end, after))
        except (ValueError, KeyError, TypeError) as error:
            raise ValueError(f"Predecessor repair phase {identifier}: {error}") from error
    end_of_window = last_end if standalone else timestamp(referenced["accounted_state"][1]["at"])
    for identifier, pair in phase_pairs.items():
        other = pair.get("phase-start", (None, {}))[1]
        if (identifier not in observed_ids and other.get("repo") in {None, repo}
                and other.get("phase") in {"implement", "review-fix", "gate-fix"}):
            other_at = timestamp(other["at"])
            other_end = pair.get("phase-end", (None, {}))[1].get("at")
            require(not (other_at <= end_of_window and (other_end is None or timestamp(other_end) >= first_start)),
                    f"Predecessor repair phase {identifier} overlaps legacy repair observations")
    if standalone:
        return uncharged, None
    final_index, accounted = referenced["accounted_state"]
    terminal = terminal_observation
    accepted_author = (accounted.get("author_agent_id") if slice_id is not None else
                       accounted.get("current_author_agent_id") or accounted.get("original_agent_id"))
    require(bool(uncharged) and final_index > anchor_index and timestamp(accounted["at"]) >= last_end
            and accounted.get("status") == "edited-unverified" and accounted.get("action") == action
            and accounted.get("repair_phase_id") == terminal["phase_id"]
            and accounted.get(counter, 0) == anchor.get(counter, 0) + 1
            and terminal["actual_author"] == accepted_author,
            f"Predecessor repair phase {terminal['phase_id']} lacks a matching charged lifecycle event")
    require(versions != initial_versions
            and versions == legacy_observed_versions(event_manifest(old, repo, accounted), anchor_manifest, names),
            f"Predecessor repair phase {terminal['phase_id']} lacks a matching charged source")
    legacy_settlement_observation(record, old, repo, terminal, accounted, record["accounted_state"]["sha256"],
                                  last_end, signers, checked_inputs)
    for _, _, event in events[anchor_index + 1:final_index]:
        at = timestamp(event["at"])
        require(event["status"] in {"blocked", "handoff"}
                and event.get(counter, 0) == anchor.get(counter, 0)
                and not any(timestamp(phase_pairs[item["phase_id"]]["phase-start"][1]["at"]) <= at <
                            timestamp(phase_pairs[item["phase_id"]]["phase-end"][1]["at"]) for item in attempts)
                and legacy_observed_versions(event_manifest(old, repo, event), anchor_manifest, names)
                == next(files for observed_at, files in reversed(snapshots) if observed_at <= at),
                f"Predecessor repair phase {terminal['phase_id']} crosses unrelated lifecycle work")
    return uncharged, (slice_id, final_index)
