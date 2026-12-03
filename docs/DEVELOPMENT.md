# Development

This repository is the source for the installed workflow snapshot. Changes here affect every project that
installs the next tag, so keep behavior, tests, templates and documentation aligned in the same change.
Follow the [code principles](CODE-PRINCIPLES.md) when designing and reviewing changes.
Directory-specific development guidance lives in [lifecycle](../workflows/ship-fix/AGENTS.md),
[tests](../workflows/ship-fix/scripts/tests/AGENTS.md), [analyzer](../skills/ship-analyze/AGENTS.md),
and [installer](../install/AGENTS.md). These files are for contributors to this source checkout.

## Local loop

```bash
cd /path/to/ship-workflow
make test
```

`make test` runs the complete standard-library `unittest` suite in four isolated processes. Set `JOBS=1`
for a sequential run or choose another positive worker count with `make test JOBS=2`. Each worker group uses
a separate temporary `SHIP_TEST_TMPDIR`. Run `make test-fast` for the fast configuration, reporting and
instruction checks while iterating. Select a module or scenario for changes outside that subset.
The full `make test` remains required before completion and release. The package targets Python 3.11+ and has no third-party runtime
dependencies. Tests must not require network access or a real model gateway.

Run one module while iterating:

```bash
cd workflows/ship-fix/scripts/tests
SHIP_TEST_TMPDIR=$(mktemp -d) python3 -I -B -m unittest discover -s . -p 'test_agent_models.py' -v
# Add -k <substring> to select a scenario.
```

The suite intentionally skips some tests in package layout that only make sense in an installed project (for
example host link checks and project-specific integration checks). A skip is not a pass for behavior covered by
the changed module; verify the relevant installed-path behavior separately when changing the installer or host
adapters.

## Continuous integration

GitHub Actions runs `make test` on Ubuntu with Python 3.11 and macOS with Python 3.14 for pull requests
targeting `main`, pushes to `main`, and manual dispatch. Both checks are required for merging into `main`.
The checkout includes history and tags used by installer tests. Local full tests remain required.

## Change map

The Run Explorer server and its bundled browser UI live under `workflows/ship-fix/`; the installer manages
the project-root `ship-view` launcher. Viewer changes should test partial artifacts, read-only access, evidence
semantics and installation/upgrade/uninstall behavior. Run `make test` and verify an installed project.
The browser's `api.js` and `common.js` provide API requests and shared state. `overview.js`, `analytics.js` and
`activity.js` render the corresponding views. The server explicitly lists the static files it serves.
Run Explorer assembles artifact snapshots in `workflows/ship-fix/view/snapshot.py`; the server handles HTTP and
background analysis. The installer records its ownership metadata in `install/install_marker.py`.
Run-local analyzer reads are confined by `skills/ship-analyze/run_io.py` using the state helper's guarded file access.
Legacy orchestrator and subagent transcript activity is parsed in `skills/ship-analyze/legacy_transcript.py`.
Phase boundary validation and transcript correlation are in `skills/ship-analyze/phase_boundaries.py`.
Usage capture is split between the host hooks, `ship_usage_capture.py`, `ship_usage_store.py` and the shared
analyzer. Exercise both installed hosts, log rotation, concurrent publication and read-only report paths when
changing the usage schema or source selection.
Path scope matching is in `workflows/ship-fix/lib/scope.py`, outside the trusted helper command directory.
Guarded artifact access and STORE declaration checks are in `workflows/ship-fix/lib/guarded_artifacts.py` and
`workflows/ship-fix/lib/store_bindings.py`.
Descriptor-pinned path and file operations are in `workflows/ship-fix/lib/descriptor_paths.py`.
The check executors share input snapshots and external input observations through
`workflows/ship-fix/lib/check_inputs.py`.
Deliverable selection, snapshots and validation are in `workflows/ship-fix/lib/deliverables.py`.
Evidence execution and input bindings are checked in `workflows/ship-fix/lib/evidence_bindings.py`.
Requirement, gate and finding evidence is validated in `workflows/ship-fix/lib/evidence_proofs.py`.
Repository and slice implementation matrix validation is in `workflows/ship-fix/lib/matrix_validation.py`.
Review and independent acceptance validation are in `workflows/ship-fix/lib/review_evaluation.py`.
Repair phase and author handoff validation are in `workflows/ship-fix/lib/repair.py`; review packet and
successor review-base construction are in `workflows/ship-fix/lib/review_packet.py`.
Batch evidence publication and per-record failure reporting are in `workflows/ship-fix/lib/evidence_batch.py`.
Evidence record preparation and artifact bindings are in `workflows/ship-fix/lib/evidence_record.py`.
Review deferrals and acceptance decisions are validated in `workflows/ship-fix/lib/review_decisions.py`.
Read-only lifecycle summaries are built in `workflows/ship-fix/lib/digest.py`.
The check runner's `--format json` output reports per-check status and published artifact references while
retaining the runner's exit codes. The analyzer's Codex accounting counts real requests after timed-out waits.
Completion certification is in `workflows/ship-fix/lib/completion.py`. Repository and slice transitions are in
`workflows/ship-fix/lib/repo_transition.py` and `workflows/ship-fix/lib/slice_transition.py`.
Repository retry inspection is in `workflows/ship-fix/lib/repo_recovery.py`, and retry evidence validation is in
`workflows/ship-fix/lib/repo_recovery_evidence.py`.
Slice integration and gates are in `workflows/ship-fix/lib/slice_coordination.py`. Schedule and batch operations
are in `workflows/ship-fix/lib/slice_scheduling.py`. Shared lifecycle test fixtures are in
`workflows/ship-fix/scripts/tests/lifecycle_fixtures.py`.
The state helper's argument parser is in `workflows/ship-fix/lib/state_cli.py`; capture and artifact validation
commands are dispatched by `workflows/ship-fix/lib/state_operations.py`.
Its finding, disposition and evidence record validators are in `workflows/ship-fix/lib/artifact_validation.py`.
First-touch baseline capture and source comparison are in `workflows/ship-fix/lib/baseline.py`.
Prepared paths and cumulative confirmed touched-scope records are in `workflows/ship-fix/lib/touched_scope.py`.
Git index and configuration parsing for guarded capture is in `workflows/ship-fix/lib/git_index.py`.
Isolated Git metadata and worktree capture is in `workflows/ship-fix/lib/git_capture.py`.
Contract rule validation is in `workflows/ship-fix/lib/contract_rules.py`. Codex transcript discovery and
usage attribution are in `skills/ship-analyze/codex_accounting.py`, and cumulative token stream processing is in
`skills/ship-analyze/codex_stream.py`. Phase-to-thread correlation is in `skills/ship-analyze/codex_correlation.py`.
Retained observations are
reconciled in `skills/ship-analyze/usage_merge.py`.
Contract loading and amendment handling are in `workflows/ship-fix/lib/contract_validation.py` and
`workflows/ship-fix/lib/amendments.py`. Repository history audits are in `workflows/ship-fix/lib/history_audit.py`.
Setup replacement publication, replacement history and predecessor reservations are in
`workflows/ship-fix/lib/setup_replacement.py`, `replacement_history.py` and `predecessor_reservations.py`.
Legacy repair reconciliation is in `workflows/ship-fix/lib/legacy_recovery.py`.
Gate-fix lineage accounting is in `workflows/ship-fix/lib/gate_lineage.py`; its caller supplies guarded history
access and recursive auditing for each operation. Setup replacement phase-envelope checks are in
`workflows/ship-fix/lib/predecessor_telemetry.py`; repair phase reconciliation is in
`workflows/ship-fix/lib/predecessor_phases.py`. Slice history auditing is in
`workflows/ship-fix/lib/slice_history.py` and receives the guarded operations and continuity validator from its caller.
Phase boundary validation and recording are in `workflows/ship-fix/lib/phase_events.py`.
Repository transition counter and recovery-seal audits are in `workflows/ship-fix/lib/repo_history.py`.
The same module checks completion certificate bindings during a historical budget audit.
Ordered lifecycle event reads are in `workflows/ship-fix/lib/history_reader.py`.
Pending repository repair reservations are inspected by `workflows/ship-fix/lib/recovery_reservation.py`.
Retry dependency observations and writer checks are validated by `workflows/ship-fix/lib/recovery_dependencies.py`.
Repository review-fix budgets and applied grant validation are in `workflows/ship-fix/lib/review_budget.py`.
Grant requests are validated in `workflows/ship-fix/lib/budget_grants.py`.
Read-only review-budget inspection is in `workflows/ship-fix/lib/review_budget_status.py`.
Approved predecessor budget continuity is checked by `workflows/ship-fix/lib/budget_continuity.py`.
Related-run discovery and replacement lineage reconciliation are in `workflows/ship-fix/lib/related_runs.py`.
Transition maps and repair budget defaults are in `workflows/ship-fix/lib/lifecycle_rules.py`.
Repository and slice transition input restrictions are in `workflows/ship-fix/lib/transition_inputs.py`.
Repository repair transition rules and their evidence collection are in `workflows/ship-fix/lib/repo_edits.py`.
Repository lifecycle scenarios are grouped in `test_ship_workflow.py` and `test_workflow_*.py`.
Slice scenarios are in `test_slice_*.py`, with parallel batch and predecessor provenance scenarios in
`test_ship_slices.py`. Shared slice setup and operations are in `slice_fixtures.py`. Codex accounting
scenarios are in `test_codex_telemetry.py`. Other telemetry scenarios use `telemetry_fixtures.py` and are
grouped in `test_ship_telemetry.py` and `test_telemetry_*.py`. State helper scenarios are grouped in `test_state_*.py` and
`test_ship_state.py`, with shared setup in `state_fixtures.py`.
Shared lifecycle imports are in `lifecycle_context.py`; replacement and partial-repair scenario setup lives in
`replacement_fixtures.py` and `partial_repair_fixtures.py`.

| Change | Files to update |
| --- | --- |
| Run creation or setup validation | `ship_state.py`, `PROTOCOL.md`, both lifecycle skills, tests and analyzer docs |
| Lifecycle, transition or artifact rule | `workflows/ship-fix/PROTOCOL.md`, `ship_state.py` or `ship_workflow.py`, tests, affected skill text |
| New helper command or flag | `ship_state.py` or `ship_artifacts.py`, `PROTOCOL.md`, role or skill text that invokes it, tests |
| Skill behavior | `skills/<name>/SKILL.md`, affected role text, `PROTOCOL.md` if the rule is shared, tests |
| Role behavior | `roles/<role>.md`, `platforms/claude/roles.json`, `platforms/codex/roles.json`, tests, docs |
| Model assignment or catalog | `install/templates/agent-models.yaml` (including `ocx_models`), `agent_models.py` tests, installation docs |
| Host capability or tool name | `workflows/ship-fix/HOST-ADAPTERS.md`, host adapter, install template, tests |
| Install or upgrade behavior | `install/install.sh`, `Makefile`, `README.md`, `docs/INSTALLATION.md` |
| Repository layout or contributor workflow | `AGENTS.md`, `docs/`, `README.md`, `CHANGELOG.md` |

## Add or rename a role

Roles are declared in four places that must agree:

1. Add or rename the role file in `roles/<role>.md`.
2. Update `ROLES` in `workflows/ship-fix/scripts/agent_models.py`.
3. Update `platforms/claude/roles.json` and `platforms/codex/roles.json` with the same key and `name`.
4. Add the role to `install/templates/agent-models.yaml` under `models` and `ocx_models` and to the tests and docs that enumerate
   roles.

Then run `make test`. The generated native files are produced by `agent_models.py sync` in an installed project;
do not commit generated `.claude/agents/` or `.codex/agents/` files to this package.

Role names are portable identifiers. Do not include a product, team or repository prefix in a role name.

## Add a helper command

Helpers are intentionally narrow:

- `ship_state.py` validates state and artifacts. It may capture source and hashes; it must not execute project
  checks or launch agents.
- `ship_artifacts.py` performs implementer-side file mechanics. It must not decide semantic success.
- `ship_run_checks.py` executes declared `argv` checks and records the real result. It must not convert a
  failure into a pass.
  Undecodable command-output bytes are replaced before log sanitization so they do not prevent exit-code recording.

When adding a command, keep output machine-readable, use write-once output paths, reject paths outside the run
directory where the contract requires that, and add focused tests for refusal paths as well as the happy path.
Update the protocol and every skill or role that must know the command.

Setup replacement tests must exercise publication recovery, related histories, slice budgets and immutable
artifact bindings in actual temporary run directories. Keep historical certificates and legacy contracts
readable when adding new replacement fields.

The canonical invocation is always one standalone command from the project root:

```text
python3 -I -B .agents/workflows/ship-fix/scripts/<script>.py ...
```

Do not introduce a fixed install-depth lookup, a variable script path, or a wrapper that hides the real command.

## Add or change a host adapter

Keep host-specific tool names, model syntax and permission registration in `HOST-ADAPTERS.md`, the platform
metadata, host hook files, and install templates. Shared lifecycle text must not name a host tool.
The hook entry points share payload normalization and response handling in `hooks/hook_adapter.py`.

An adapter change needs a test for the native response shape and the path-resolution behavior. If a host cannot
provide fresh-context dispatch or a required user decision, the workflow records the phase blocked or handed off;
it does not silently continue with inherited context.

## Documentation rule

Every behavior, path, command, role, model or installation change updates the affected documentation in the same
change. This is a repository invariant, not a release task.

Before finishing:

1. Search for the old term or path (`rg -n 'old-term'`).
2. Update `README.md`, `docs/`, `AGENTS.md`, `PROTOCOL.md`, skill text and tests as applicable.
3. Record user-visible changes in `CHANGELOG.md` using the release-note rules below.
4. Re-run `make test`.

If a required documentation correction is outside the authorized scope, report the gap instead of claiming the
docs are current.

## Release notes

Choose release versions using semantic versioning: increment PATCH for backward-compatible bug fixes and small
corrections, MINOR for backward-compatible features, and MAJOR for incompatible changes. Reset the lower
components when incrementing a higher component. A release number must reflect the actual compatibility impact;
do not relabel an incompatible change or new feature as a patch solely to fit a planned version.

Write commit subjects as `type(scope): description`, with the scope optional. Use `feat` for a new capability,
`fix` for a correction, `perf` for performance, `refactor` for restructuring, `docs` for documentation, `test`
for tests, `build` for build or dependency changes, `ci` for CI, `style` for formatting and `chore` for other
maintenance. Use a short imperative description, for example `fix(installer): preserve existing hooks`.
Mark incompatible changes with `!` before the colon and explain the migration in the commit body.

Group user-visible changes under the next version in `CHANGELOG.md`, using these headings only when needed:

- `### Breaking Changes` — incompatible behavior and the action needed to migrate.
- `### New Features` — new capabilities (`feat`).
- `### Improvements` — improvements to existing behavior or performance (`perf` or user-visible `refactor`).
- `### Bug Fixes` — corrections to existing behavior (`fix`).
- `### Documentation` — significant user-facing documentation changes (`docs`).

Write concise bullets in English describing the resulting behavior, not the implementation or commit history.
Include a pull request or issue link when available; never invent one. Omit internal-only `test`, `build`, `ci`,
`chore`, `style` and `refactor` changes unless they have a meaningful user-facing effect. Use the same grouping
in release notes. Existing commits do not need to be renamed.
Before the first release, keep changes under `v1.0.0`; afterwards, collect pending changes under `Unreleased`
and move them to the new version when preparing a release. Remove the empty `Unreleased` heading at release time;
create it again when recording subsequent changes. Never rewrite published release notes to conceal a later change.

## Release

From the source checkout, invoke `/release vX.Y.Z` in Claude Code or `$release vX.Y.Z` in Codex.
The skill is part of the source checkout. Publishing uses the checkout's GitHub `origin` and authenticated
Git and GitHub CLI access.

1. Prepare the dated changelog section on a release branch and open a pull request targeting `main`.
2. Wait for both required CI checks, merge the pull request, and check out the resulting `main` commit.
3. The publisher verifies the commit is on the first-parent history of GitHub `main`, runs `make test`,
   creates an annotated tag, installs that tag in a scratch project, and runs `agent_models.py check`.
4. The publisher pushes the tag and creates and verifies the GitHub Release with `vX.Y.Z` as its title and
   the matching changelog section as its notes.

For a prepared, clean commit, the same publisher runs from the source root:

```sh
python3 -I -B .agents/skills/release/scripts/publish.py vX.Y.Z
```

Retry an interrupted publication from the same commit. Keep published tags and releases intact.
