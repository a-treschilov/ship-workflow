# Changelog

## v1.15.0 - 2026-12-03

### Improvements

- Reduce agent-wait polling and report requests after timeouts and orchestrator cost per closed agent phase.
- Include current state hashes and pending bindings in lifecycle digests and offer structured check summaries.

### Bug Fixes

- Keep prepared but unchanged files out of touched scope and validate first-touch baselines for changed paths.
- Restrict Codex run accounting and orchestration metrics to the selected session when overriding a session.

## v1.14.1 - 2026-12-02

### Improvements

- Require passing Linux and macOS tests before merging changes, and publish releases from merged commits.

## v1.14.0 - 2026-12-02

### Improvements

- Run the full development test suite in parallel and provide a fast local test command.

### Documentation

- Document code design, automated test coverage, and Boy Scout principles for contributors.

### Bug Fixes

- Recover Run Explorer analysis after malformed analyzer responses and skip non-object transcript records.
- Retain the installation backup and report affected paths when rollback cannot restore every managed file.
- Bind completion certificates to unchanged verified history and enforce read exclusions during transition sealing.
- Continue analysis and Run Explorer snapshots when finding fields or phase timestamps have invalid types.
- Report invalid evidence batch inputs, duplicate outputs and publication failures as per-record errors.
- Enforce contract read exclusions when loading evidence batches and their input files.
- Enforce contract read exclusions when loading repository and slice transition requests.
- Reject symlinked repository and slice histories when publishing lifecycle transitions.
- Enforce contract read exclusions when loading phase requests, review matrices and evidence records.
- Enforce contract read exclusions and reject symlinked directories when processing parallel batches.
- Enforce contract read exclusions when validating recorded review decisions.
- Enforce contract read exclusions when reading review-budget grants and repair capsules.
- Enforce contract read exclusions when reading repair phases and recovery declarations.
- Enforce contract read exclusions when validating scope and requirement amendments.
- Enforce contract read exclusions when building lifecycle digests.
- Enforce contract read exclusions and reject symlinked slice histories when creating completion certificates.
- Enforce contract read exclusions when validating slice integration and recovery artifacts.
- Enforce contract read exclusions when checking accepted slice files and deliverable bindings.
- Enforce contract read exclusions when validating evidence, deliverable snapshots and phase boundaries.
- Preserve the managed Run Explorer launcher when an installation rolls back and remove it when the selected snapshot does not provide it.
- Continue run analysis when artifacts contain invalid JSON object types and handle historical timestamps without time zones.
- Preserve declared check exit codes and evidence when command output contains undecodable bytes.
- Prevent symlinked run-local metadata and qualitative artifacts from exposing files outside the run.

## v1.13.1 - 2026-12-01

### Bug Fixes

- Show reserved repo review-fix passes and their phase status in budget and digest reports.
- Continue an unsuccessful reserved repo review-fix retry with a sealed attempt chain and fresh finding evidence.

## v1.13.0 - 2026-12-01

### New Features

- Continue a blocked repository review fix with sealed partial changes, author handoff and a reserved review pass.

### Bug Fixes

- Remove the empty Unreleased heading when preparing a release.

## v1.12.0 - 2026-11-30

### New Features

- Show estimated token costs and usage by repository and slice, including the observed run total.

### Improvements

- Summarize repository and slice progress in Run Explorer, with detailed analytics and cent-rounded USD display.
- Improve repository status card spacing and readability.

## v1.11.0 - 2026-11-30

### New Features

- Estimate model token costs in USD for run phases and orchestrator usage using public or project-configured rates.

### Bug Fixes

- Accept approved plan-gap grants for registered requirements across repositories and validate grant history before writing.

## v1.10.0 - 2026-11-30

### New Features

- Add explicitly approved mandatory requirements to a started multi-repository fix while preserving its contract, history and budgets.

## v1.9.0 - 2026-11-29

### New Features

- Persist measured agent and orchestrator token usage for new runs and show retained observations after local log rotation.

### Improvements

- Show repository blockers, observation boundaries and separate phase and orchestrator usage in Run Explorer.

### Bug Fixes

- Preserve available tool-call IDs in phase boundaries and include resumed sessions in Claude transcript correlation.
- Attribute request coverage using run identity before phase timing and exclude unrelated sessions.
- Hide service snapshots from the run catalog while retaining historical runs.

## v1.8.1 - 2026-11-27

### Improvements

- Merge the latest main history into the release checkout before testing and publishing.

### Bug Fixes

- Report every required check in both runner entry points and distinguish selected-check batch results from phase status.
- Record slicer proposals before sealing the contract and bind the approved schedule to their telemetry and inputs.

## v1.8.0 - 2026-11-27

### New Features

- Let users defer an eligible review Suggestion with a reason before exhausting repair passes, while retaining the decision in reports and certificates.
- Report the next repository review repair action, author and available inputs with a read-only check.

### Improvements

- Make the release workflow's fast-forward of GitHub main an explicit release step.

### Bug Fixes

- Provide default review criteria for first runs while preserving project rubrics.
- Keep quick-start installation pinned to the checked-out snapshot that supplies the documented launcher.

## v1.7.0 - 2026-11-25

### New Features

- Inspect a setup replacement without publishing its artifacts and bind publication to the checked inputs.
- Reconcile legacy repair phases during replacement when sealed host observations prove their source changes and lifecycle accounting.
- Bind a successor's review packet and repository review to the audited predecessor first-touch base.
- Carry approved predecessor documentation paths as repository-owned scope in a successor slice schedule.

### Bug Fixes

- Check Codex session capabilities before run setup and support identified results from untargeted waits.
- Preserve Claude worktree isolation for ordinary tasks while workflow agents share their source.
- Preserve readable lifecycle history when an immutable JSON write fails before publication.

## v1.6.1 - 2026-11-25

### Bug Fixes

- Reconcile closed unsuccessful repair attempts with source evidence and a recorded retry when replacing a setup-only run.
- Report unsupported and unselected required gates accurately in CLI results and phase telemetry.

## v1.6.0 - 2026-11-25

### New Features

- Replace a setup-only run with a new contract while retaining its setup artifacts and predecessor budgets.

### Improvements

- Fast-forward GitHub `main` and push the annotated release tag atomically before creating the GitHub Release.

## v1.5.0 - 2026-11-23

### New Features

- Declare when deliverables become required for slice and whole-repository review, and report pending and stale versions in the run digest.
- Bind large deliverables and check inputs in approved external stores with sealed streaming SHA-256 manifests and verify their published versions through completion.

## v1.4.2 - 2026-11-23

### Bug Fixes

- Enforce read exclusions before Git lists tracked source paths, including case and Unicode aliases. Guard
  metadata and ignore rules during restricted captures so Git cannot follow pointers into excluded trees.
- Preserve restricted source capture for system and conditional Git ignore configuration, reftable refs
  and sparse indexes. Block symlink swaps while opening worktree paths or Git metadata.

## v1.4.1 - 2026-11-23

### Bug Fixes

- Validate predecessor histories with approved scope amendments after a successor is created.
- Enforce read exclusions during historical scope amendment and budget continuity validation, including nested
  artifact reads, symlink resolution, and Git index lookup.

## v1.4.0 - 2026-11-23

### Bug Fixes

- Carry verified gate-fix usage across successor runs and report inherited, local and remaining attempts.
  Honor existing review grant sources and verify every repository entry in completion certificates.

### New Features

- Publish an annotated tag and GitHub Release from the source checkout with the `release` skill.
  The GitHub Release uses the version as its title.

## v1.3.3 - 2026-11-21

### Bug Fixes

- Resume repo review in the same run after slices reaccept authorized integration repairs. Record one repo
  repair pass and require fresh whole-repo review.

## v1.3.2 - 2026-11-21

### Bug Fixes

- Capture nested directories with read exclusions enabled when they contain Git metadata.

## v1.3.1 - 2026-11-20

### Bug Fixes

- Allow authorized integration checkpoints to bind dependent slices to newly accepted predecessor states.
- Capture, compare and track confirmed alternate path spellings as one filesystem entry while preserving historical manifests and verified first-touch baselines.

## v1.3.0 - 2026-11-18

### New Features

- Allow users to accept open review findings after exhausting the repair budget.

### Improvements

- Show full open review findings and severity counts in repository review-budget checks.

### Documentation

- Explain how projects configure review criteria and how review passes are recorded.

## v1.2.0 - 2026-11-18

### New Features

- Explore ship and fix runs in a live local browser with `./ship-view`.
- Create run metadata safely and record contract-validation setup failures as telemetry.

### Improvements

- Configure the OCX example assignments in the model template and validate the profile when applying it.
- Show run progress, remaining steps, phase durations and available token usage in Run Explorer, including a token summary on the overview.
- Use `gpt-6.2-sol` for the OCX reviewer, plan-checker, and slicer example assignments and catalog.
- Identify related ship and fix runs and support user-approved recovery of independent review-budget histories.
- Resolve an exact run name before matching run ID prefixes in `ship-analyze`.

### Bug Fixes

- Keep run details updating when an individual artifact contains incomplete JSON and identify unavailable data accurately.
- Validate ship contracts with read exclusions and declared deliverables without losing the contract path.

## v1.1.0 - 2026-11-17

### New Features

- Carry user-approved review-budget decisions into a successor repo or slice while preserving historical states.

### Bug Fixes

- Avoid traversing excluded paths during untracked source capture and initialized scope checks.
- Apply read exclusions to opt-in check captures, execution specifications and declared input snapshots.

## v1.0.0

### New Features

- Snapshot declared deliverables and verify the selected published versions before review and completion.
- Exclude declared paths from source capture and update matrices from a prior version.
- Bind declared check inputs and runner execution records to their evidence.
- Allow approved requirement amendments to update the effective data scope.
- Provide the `ship`, `fix` and `ship-analyze` skills, lifecycle protocol, helpers and trusted-command hooks.
- Support scope and requirement amendments, successor-run budgets, author recovery, slicing and parallel batches.
- Install for Claude, Codex or both, with inherited host models by default and optional OCX assignments.
- Support host-specific model overrides and target individual hosts when syncing or checking agents.
- Install pinned local snapshots or explicitly use the working tree with `--dev`.

### Improvements

- Allow run analysis against an explicitly selected workspace and reject ambiguous run prefixes.
- Use portable agent role names and project-agnostic defaults, examples and protocol text.
- Preserve existing project settings when installing or removing package-owned hooks and links.
- Remove the worktree hooks' dependency on `jq`.
- Allow gate-fix phase telemetry to specify an attempt number.
- Provide installation, architecture and development documentation and a `CLAUDE.md` entry point.

### Bug Fixes

- Validate evidence supplied by unverified matrix rows before review.
- Preserve unchanged pre-existing work when checking an implementer's write scope.
- Restore managed files after a failed installation or upgrade and propagate agent generation and check failures.
- Register the Claude trusted-command hook and resolve the installed protocol reference correctly.
- Reject unresolved local refs and accept unambiguous legacy role prefixes in existing model configurations.
- Validate repair phase bindings, declared slice schedules and recovery author identity.
- Apply initialized exclusions when checking captured artifacts.
- Correct glob matching, bounded check execution, gate log sanitization and capsule exclusion fingerprints.
- Fix non-git scope checks and resolve project roots independently of installation depth.
