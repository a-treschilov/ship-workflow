# Development

New `/ship` and `/fix` requests enter through their skill and `ship_run.py auto`. The skills' `references/legacy.md`
files retain the historical interactive procedure for existing runs and explicitly requested from-review recovery.
Keep the default entry instructions, installed references and bootstrap/controller behavior aligned.

This repository is the source for the installed workflow snapshot. Changes here affect every project that
installs the next tag, so keep behavior, tests, templates and documentation aligned in the same change.
Follow the [code principles](CODE-PRINCIPLES.md) when designing and reviewing changes.
Start with the requested end-to-end behavior and use the smallest design that satisfies it. Cover required failure
cases, but add extra layers and scenarios only for a concrete requirement, observed failure or supported condition.
Directory-specific development guidance lives in [lifecycle](../workflows/ship-fix/AGENTS.md),
[tests](../workflows/ship-fix/scripts/tests/AGENTS.md), [analyzer](../skills/ship-analyze/AGENTS.md),
and [installer](../install/AGENTS.md). These files are for contributors to this source checkout.

## Local loop

See the [test map](TEST-MAP.md) for the current evidence, integration boundaries and coverage-preserving
migration procedure.

```bash
cd /path/to/ship-workflow
make test
make test-unit
make test-integration
make test-unclassified
```

`make test` runs the complete standard-library `unittest` suite in four isolated processes. Set `JOBS=1`
for a sequential run or choose another positive worker count with `make test JOBS=2`. Each worker group uses
a separate temporary `SHIP_TEST_TMPDIR`. Run `make test-fast` for the fast configuration, reporting and
instruction checks while iterating. Select a module or scenario for changes outside that subset.
The test make targets precompile workflow and test modules into ignored `__pycache__` directories before running;
the isolated Python test processes use these caches without writing additional bytecode.
The runner reports discovery time and, for grouped execution, the ten slowest groups.
Lifecycle helpers also reuse selected internal modules within each process, keyed by module name and installed
path. Each standalone helper invocation starts a fresh process and loads its own modules.
Keep tests independent: create a separate temporary run and restore mocks for every case, so tests can run alone,
in any order, and concurrently. Cover full lifecycle wiring, real subprocesses, filesystem boundaries, and evidence
validation with representative integration scenarios. For other variations, start from a minimal valid state and
exercise the responsible entry point without repeating unrelated phases. Preserve rejection, retry, and evidence
assertions; do not share mutable run state or weaken lifecycle rules for speed. Compare timings before and after
changing slow tests and retain integration coverage for each distinct boundary.
Keep multi-stage lifecycle scenarios separate from unit and focused integration cases, grouped by the behavior
they exercise. They may span several source modules and are included in the integration selection. The scheduler
suite uses `test_autonomous_schedule.py` for scenarios, `test_autonomous_schedule_integration.py` for other
integration cases, and `test_autonomous_schedule_unit.py` for isolated decisions.
Reviewed whole-module classifications live in `workflows/ship-fix/scripts/tests/suite_categories.py`; classify
by the actual boundary, including every case returned by custom `load_tests`. Unreviewed or mixed modules remain
unclassified. `make test-unit` selects reviewed unit modules; `make test-integration` selects integration plus
unclassified modules; their disjoint union is the complete suite. `make test-unclassified` selects just the
remaining review backlog. These selections do not change `make test`, `make test-fast`, or CI. The runner also
accepts `--category unit|integration|unclassified`; it cannot be combined with `--fast`.
Long isolated test classes may set `ship_test_batch_size` to a positive group size; classes with shared class
fixtures stay together regardless of that setting. A module with custom `load_tests` stays together by default;
after verifying that every returned test is independent, it may set `ship_test_independent_load_tests = True` to
use the normal per-class grouping. Module fixtures still keep the whole module together. Do not opt in when
custom discovery creates state shared by its returned cases.
For distributed execution, `make test JOBS=2 TEST_ARGS="--batch-size 1 --shard-index 0 --shard-count 128 --discovery-buckets 32"`
runs one zero-based shard. Run every index from 0 through 127 to cover the complete suite; a single shard is
not a full test run. `--batch-size` splits tests only when module and class fixtures allow it. Keep shard count,
discovery bucket count, suite and revision identical across all shards. Partitioned discovery requires test modules
directly under the test directory and fails if nested test modules are present. It estimates bucket sizes from
test method declarations and assigns more shards to larger buckets. This estimate does not measure runtime or
dynamically generated tests, so individual shard durations can still vary.
Run specific unittest module, class or method identifiers with `python3 -I -B workflows/ship-fix/scripts/tests/run_tests.py --jobs 4 test_module.Class.test_method`. Invalid identifiers fail the run. Explicit identifiers can be sharded but cannot be combined with `--fast` or partitioned discovery.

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

GitHub Actions divides the full `make test` suite into 128 Ubuntu/Python 3.11 shards for pull requests to `main`,
pushes to `main`, and manual dispatch. Three macOS/Python 3.14 jobs cover installation, guarded filesystem access,
locks and autonomous lifecycle recovery. The `Tests` checks for each platform require its jobs to pass. Each job has
a 15-minute timeout; runner queue time is separate from execution time. CI shards precompile modules in their own
checkout and fetch history and tags used by installer tests.

The separate Full macOS suite workflow runs all 128 macOS shards weekly and on manual dispatch; it does not gate
individual PRs or releases. This trades immediate coverage of every macOS scenario for shorter queues. The publisher
still requires a full local `make test` before release.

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
Guarded path resolution retains a bounded chain of directory descriptors, rechecks their identities and falls
back to reopening parent directories for deep paths or descriptor exhaustion. Symlink checks compare both
identity and link text, since a filesystem can reuse an inode after a replacement. Test excluded-path access,
symlink and directory swaps, fallback and descriptor cleanup when changing this traversal.
Slice scope enumeration prunes Git metadata and real reserved workflow-history directories; it still observes
symlinks at reserved history paths and rejects an explicitly targeted history directory.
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
Autonomous sequential slice execution is in `autonomous_slice*.py`; its author and repair evidence is audited by
`slice_author_binding.py`, `slice_author_retry.py`, `slice_repair_retry.py` and the `agent_slice_*_proof.py` modules.
`autonomous_slicer.py` journals an independent proposal, `autonomous_slicer_selection.py` selects a sequential
candidate, and `autonomous_slicer_candidate.py` binds the proposal and schedule to contract publication. Exercise
re-entry, recorded partial edits, first-touch baselines, source drift, historical audit and real independent review
when changing these paths. Parallel batches and cross-repository sliced handoffs remain separate lifecycle paths.
`slice_adoption_proof.py` binds non-Git slice adoptions to the task and preserved inventory. Slice author retry
chains account for technical and scope-reconciliation budgets separately and verify that the full inventory
matches the recorded observation before redispatch.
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
When changing autonomous repair limits, exercise current and predecessor accounting, historical audit,
exhaustion and completion certificates for repositories, slices and gates.
For delegated slicer selection, validate the original authorization time, chosen proposal, schedule seals and
the corresponding refusal paths.
The agent operation journal and process-group guard are in `operation_journal.py` and `process_guard.py`.
An independent design review identified a way to establish check boundaries using existing components: dispatch one declared empirical check per existing
journaled operation and aggregate the verified results. This requires changes to task identity, evidence aggregation,
retry selection and historical validation; `--ids` alone does not provide those guarantees. Preserve an existing
group operation as-is when its outcome is live or uncertain. Guardian loss and possible process-group ID reuse
must also be considered before using a new process-group observation to authorize repair.
Detached workers append their own startup failures to the run-local `*-worker-stderr` diagnostic; it is not
an operation result or evidence of source changes. The worker diagnostic obeys inherited read exclusions.
Shared operation and repository lock files use exclusive creation followed by opening the existing file; this
avoids concurrent `O_CREAT` failures on macOS while retaining no-symlink checks.
`agent_operation.py` binds host output to a prepared task, and `agent_phase.py` records its lifecycle boundaries.
When a reader encounters a busy operation lock, historical proof can read a completed operation only if its
recorded phase end and every consumed artifact match the sealed hashes. Ordinary inspection still reports the
operation as running while an exclusive lock is held. Exercise simultaneous readers and modified sealed artifacts together.
Operation observers take shared read locks, allowing concurrent readers while an exclusive worker lock still
reports the operation as running.
Test worker interruption, process-group exit, concurrent repository locks and response provenance together.
Read-only reviewer responses are normalized by `agent_review_response.py`, published by `agent_review.py` and
bound to lifecycle history by `agent_review_proof.py`. Exercise repository and slice reviews and stale source.
State-bound autonomous checker phases bind their dispatch to the gates-passed state and recheck its source after acquiring
the repository lock. `agent_assessment_result.py` parses and normalizes checker responses;
`agent_assessment.py` validates returned assessment evidence before publication. `agent_assessment_proof.py`
binds the assessment to the actual independent checker response for transitions and history audit.
`autonomous_assessment.py` dispatches that checker after gates and retries technical failures within the
authorized limit. For effective fix additions, the operation-bound checker receives the approved amendments and
sealed evidence; empirical additions use a separate checker proposal and a journaled command with bounded
technical retries. Pre-existing permitted files are preserved before execution, and changes to those files stop
the check with a baseline reference. It preserves a complete, source-bound
assessment of unmet or unverified criteria as a gap artifact; that artifact is not a verified assessment.
`amendment_check_retry.py` retires a failed pre-intent check worker under its operation lock and records hashes of
its task, launch request and diagnostic before a bounded retry. Exercise live-worker contention, diagnostic tampering and
attempt relaunch alongside the successful retry.
The shared `preintent_retirement.py` also serializes retirement of failed matrix-refresh and checker workers
against dispatch; verify that retired attempts cannot be relaunched. `agent_preintent_retry.py` binds the actual
read-only reviewer or checker task, phase, source and diagnostic; the final review or assessment seals retired attempts.
`preflight_preintent_retry.py` records a preflight worker failure before intent under the same lock; the passing
preflight seals prior retired attempts. Test exhausted budgets, altered diagnostics and actual passing evidence.
`preflight_recovery.py` binds separately authorized post-correction rechecks to failed operations or confirmed
retired worker launches and the initialized
state. Test exhausted technical and recovery budgets, unchanged earlier attempts, tampered recovery records, no
second dispatch while the prior attempt is live, worker loss after a confirmed process exit, and the actual passing
check and its sealed history.
Repository pre-review uses the same retirement and seals its attempts; a failed retried check must still flow
through the bound author repair and retain the failed-check evidence.
Slice pre-review also binds the slice identity and integration checkpoint. Test a real failed check after a
retired launch, its original-author repair, and historical audit of both forms of attempt.
`gate_preintent_retry.py` handles the equivalent failure before the gate runner records its phase; its successful
transition or author repair seals the prior launches. Verify retry exhaustion and actual failed-gate routing.
If additions postdate the current implementation matrix, `autonomous_matrix_refresh.py` obtains read-only
author mappings and `agent_matrix_refresh_proof.py` audits the source, actual response and bounded retry chain.
The author may report that an addition is not implemented; the row remains unverified for independent assessment.
Test changed source, forged rows, retries, earlier prompt versions and later amendment history.
`fix_amendment_recheck.py` identifies approved additions made after a verified assessment; the scheduler reopens
the unchanged source for a fresh review and assessment without spending a repair pass. Test earlier approvals,
unsealed assessments, later history and changes to the recorded source.
Supported plan-gap repairs validate that artifact and the review-fix budget before dispatch, and audit the
checker, author and resulting capsule. Sliced recovery binds each contributing original author and affected
dependent recheck to the immutable assessment and schedule. Test exhausted budgets, partial work preservation,
independent slice reviews and fresh repository review and assessment after repair.
The checker may return static observations for captured source paths; their inspection and evidence records
are checked against the actual response and sealed for history. Test forged references and attempts to replace
empirical evidence. Operation-bound static additions bind the inspection to the actual checker response;
external deliverable bindings retain their existing rules. Test approved-command substitution, tampered
protection records, failed empirical checks, interruption and source changes alongside successful acceptance.
`autonomous_review.py` composes those pieces for one repository review: it validates submission, prepares a
packet, resumes the state-bound dispatch and records a validated review transition. For an autonomy contract it
reconciles observed technical failures against the pre-review state and applies that state's retry limit, without
retrying a reported substantive blocker. It is an internal step, not a run supervisor; interruption recovery,
retry accounting and finding outcomes need integration tests when its caller changes.
`autonomous_gates.py` journals whole-repository gate execution, rechecks the reviewed state after acquiring the
repository lock and advances only with validated gate evidence. A lost worker does not imply a failed check;
the guarded process group can finish and its phase result and evidence remain subject to normal validation.
The supervisor obtains source-bound independent static inspections before running empirical gates;
unsupported or unverified gates still block the transition. A historical autonomous static-check task with the
older runner command is observed without rewriting or restarting it; an unstarted, completed or retired task
blocks for reconciliation because automatic migration is not supported.
For a supported unsliced pre-review, the scheduler snapshots declared deliverables and binds the selected
manifest to the predecessor state and the pre-review evidence. A changed deliverable is not reused as the
same snapshot. For the new checker policy, materialized static assessment evidence is bound to the sealed
predecessor deliverable manifest; later review and assessment still require their normal independent proof.
It also runs declared preflight probes from initialized state, verifies their evidence and prerequisites, and
advances to ready only when all pass. Failed probes use bounded technical retries with immutable attempts;
unsupported probes or exhausted failures stay blocked without starting an author.
The same module runs declared pre-review checks from implemented or edited-unverified state and records a
pre-review phase; a successful process exit does not pass unsupported or missing checks.
It also reports failed pre-review checks whose recorded exit codes and source-bound evidence agree. Exercise
multiple failures, unsupported checks and changed evidence.
`check_paths.py` keeps conventional check artifact names compatible and isolates path-like or overlong IDs in
hashed subdirectories. Exercise both runner evidence and autonomous gate repair with the original ID.
`autonomous_setup.py` accepts a prepared contract and a run-local descriptor named
`inputs/autonomy-scope-<state.digest(repo)>.json` with exactly `schema_version: 1`, `run_id`, `repo`,
`contract_sha256`, `scope`, `source_scope` and `excludes`. It validates setup, captures the initial source,
and seals the descriptor in the initialized state. Re-entry preserves the original capture. Test interrupted
setup, changed source or descriptor and mutation of scope before preflight. Proposal-mode plan-checker can
suggest the contract and descriptor; it cannot certify semantic completeness.
`autonomous_proposal.py` compiles a proposed contract and scopes using the caller's exact input bytes,
authorization, repository mapping, read policy and independently selected rubrics. It assigns the autonomous
defaults and returns canonical contract bytes and a bootstrap digest; it does not perform semantic plan
extraction. `autonomous_publication.py` publishes a compiled candidate only into an exclusively initialized
run carrying that digest, preserving exact plan bytes and validating the contract before publication. Test
changed input, omitted repositories, path exclusions, interrupted publication and protected fields.
`ship_run.py proposal-context --workflow ship|fix --request REQUEST --repositories JSON --read-policy JSON`
also accepts `--plan-path` for ship. It returns the exact UTF-8 input, its byte hash, authorized repository
mapping and an incomplete proposal skeleton without creating a run. It applies the caller's read exclusions
before opening the plan and does not infer requirements or establish authorization. `--format prompt` returns
the corresponding read-only `plan-checker` proposal-mode handoff in a JSON `prompt` field. `ship_run.py propose`
starts or observes that role as a journaled operation in `plans/.proposal-operations/`; pass the same inputs
plus `--host` and `--executable` to rejoin it. The returned proposal is untrusted: the caller still needs to
compile and validate the saved `proposal_path`, prepare the bound run and launch the controller. Technical planner
failures and confirmed exits without a result can consume up to three separately journaled retries. An explicit
planner blocker or an unconfirmed live process is not automatically repeated.
`ship_run.py auto-step` accepts the same inputs as `launch` without `--proposal`. It starts or observes the
planner and, after a proposed result, calls normal preparation and controller start. It currently requires the
caller to repeat the step while planning; it is not itself a detached bootstrap supervisor.
`ship_run.py auto` starts a detached journaled bootstrap that repeats `auto-step` until it starts the controller
or encounters a real blocker. Repeating the same authorized input observes or rejoins the original bootstrap,
preserving its first authorization and run identity. A changed plan for the same request is rejected rather
than creating another bootstrap; earlier bootstrap directory layouts are still discovered. A failed process after
operation intent remains uncertain because it may already have launched a controller; inspect its effects before
any further action. A confirmed pre-intent launch failure can be retired and retried within the original attempt
limit. The bootstrap result supplies the controller
contract path; subsequent `auto` calls refresh controller status and revalidate a completed fix against its
certificate and source. Not all lifecycle stages are automated.
`ship_run.py auto-status` takes the returned `--bootstrap-dir` and original `--repositories` / `--read-policy`
JSON. It is read-only and can observe the existing bootstrap when the plan has changed or is unavailable;
it never starts a replacement worker.
For host-bound observation, `--target-contract` and `--target-sha256` must be supplied together from the host's
independently retained selection. The bootstrap receipt and controller observation must match before the
contract is opened for diagnosis. This option does not establish a trusted original policy, bypass helper-loading
restrictions or authorize a resume.
`bootstrap_preintent_retry.py` retires a confirmed launch failure under the operation lock and binds the frozen
configuration, launch, deadline and diagnostic before `auto` retries. Check contention, exhausted attempts,
tampered diagnostics and status-only observation without resetting bootstrap identity or its deadline.
Rejoining a running worker validates its recorded launch rather than assuming the current Python executable
matches the one that started it.
New bootstraps bind a non-resetting 24-hour preparation deadline, shared by the bootstrap and its planner
process groups. The compiled contract carries the same absolute deadline into lifecycle scheduling, so
preparation time is deducted. Earlier bootstrap records and contracts without the field retain their original
behavior without rewriting their history.
Before run creation, rejected proposal validation is recorded and fed back for at most three revisions.
The original input is rechecked on every bootstrap iteration and technical retry usage is carried across
revisions. The ordinary post-publication validation and independent acceptance remain required.
Automatic bootstrap also rejects check declarations that its executor cannot run before creating a run; the
planner may suggest an equivalent empirical `argv` or legacy `command` check, but cannot silently waive an obligation.
It also rejects multi-repository proposals unless they declare independently executable repositories or a
supported handoff. An independence declaration requires disjoint roots, no cross-repository criteria or
contracts and no shared external stores;
the scheduler processes each sequentially and rechecks earlier verified source. General coupled build and sync
remain unsupported by the autonomous scheduler.
`repo_handoffs.py` validates producer/consumer declarations and can inspect a verified producer's
sealed deliverable and required gate. Consumer paths must be captured in the initial scope and both sides of
the handoff must be inputs of the consumer's independently executed required gate. Autonomous preparation and
scheduling support the bound consumer lifecycle when it uses no unsupported cross-repository contracts,
external stores, slices or from-review mode. The preflight holds shared producer locks and an exclusive
consumer lock.
At the ready state, `repo_handoffs.capture` rechecks both sides under those locks and records the exact producer
states, deliverable versions and gate evidence. Re-entry refuses to replace that record with a different version.
`validate_capture` checks the recorded state, manifest, snapshots and gate against sealed producer history;
its current mode also rejects changes after capture. The operation-bound implementer can consume this handoff
with producer read locks and consumer write locks, and its transition seals the producer history. Autonomous
review, gate and plan-gap repair prompts retain that original binding; implementer preflight rechecks it after
locking, including the producer's current state. The scheduler checks the original producer binding at each
consumer stage and dispatches eligible consumer edits sequentially.
The consumer's `verified` transition checks the captured producer history, the accepted consumer criterion and
the required gate's local input binding to the handed-off artifact, and requires their evidence to be sealed in
the event. History audit checks the historical binding, while completion and autonomous completion status
also require current inputs. A shared mandatory criterion is supported when every earlier participant has a
direct handoff to its final assessment owner. `cross_repo_observation.py` binds the verified producer histories
and source manifests at both checker boundaries; the checker holds shared locks and its evidence seals the exact
dependency manifests. Its prompt binds each producer's effective read exclusions. Test stale producers, producer
changes during checking, excluded producer paths and historical replay. General cross-repository synchronization
remains unsupported.
`plan_links.py` rebases a plan's Markdown destinations and can retarget links in a referring index. It preserves
relative targets across a move, handles quoted HTML URL attributes, ignores fenced and inline code, and refuses
ambiguous URL syntax. The plan rebaser is used for preview preparation; index retargeting is not yet connected
to publication.
`autonomous_implementation.py` captures scope-checked partial author edits after an eligible technical failure or reported interruption.
New unsliced Git initialization uses a sealed full-worktree candidate and shared baseline primitives. Test ignored
and existing user files, protected generated output, phase-bound backup tampering, direct adoption, partial retries,
read exclusions, special files, reserved history inside the repository, tracked history files, legacy history and
locked preflight drift. Exercise protected paths before repair, including a technical retry and a tampered backup.
A Git-invisible protected path must never be treated as author-owned solely because it exists.
For new autonomous sliced Git runs, `slice_source_scope_record` captures ignored files already present in approved
slice write scopes before initialization. Its run-local record binds the initial source to the contract, descriptor
and schedule; source drift before initialization and altered historical records must fail. Exercise these checks
with an ignored user file and ensure read exclusions are never crossed. Initial Git slice author attempts bind
their full approved-slice source at phase start and at locked preflight; test unregistered new, ignored, existing
and deleted files, unfamiliar work, tampered evidence and distinct retry budgets.
`autonomous_slice_checks.py` retries recorded failed check attempts within the technical budget, using distinct
phase and operation IDs and revalidating the prior failure and slice state. Test transient success, exhaustion,
rewritten failure output and interrupted retries; unknown results must not initiate a retry.
`autonomous_slice_gate_repair.py` resumes the original author after `slice_gate_failure.py` binds complete failed
checks and `slice_gate_reservation.py` records a shared repository gate-fix attempt. `slice_gate_retry.py` audits
technical retries and registered partial checkpoints; `agent_slice_gate_proof.py` audits the final handoff.
Test repeated reservation, concurrent callers, inherited budgets, changed source, partial work, new in-scope
files, tampered evidence and fresh independent review. For new non-Git runs test unregistered added, existing and
deleted files against the initial inventory, unfamiliar work, report and adoption tampering, scope drift before and
after phase start, and separate technical and scope-reconciliation budgets.
For new non-Git inventory contracts, `non_git_inventory.py` captures the permitted tree and preserves original
regular-file and symlink baselines before dispatch. Special filesystem entries are recorded by type and identity
without opening their contents; they are not certified as source files. The inventory skips real reserved
workflow-history directories under the project's `plans/`, while observing a symlink at such a path and rejecting
an explicitly scoped file excluded from the inventory. `scope-check --reconcile` reports unregistered paths and a
complete source observation; `adopt-edit` binds recognized in-scope edits to the initial
baseline and records their adoption for audit. The next author decides whether to include a change, and independent
review and acceptance remain required. Technical and scope-reconciliation attempts have separate budgets. A
completed author response whose output paths do not match its assigned evidence directory is a technical failure,
classified from the response without opening those paths. Existing scope-reconciliation decisions retain their
category during replay. Test interrupted retries, tampered adoption records, source drift after a decision and
unowned baseline collisions.
The internal `scope-check --reconcile --observe-only` mode inspects the existing inventory and scope without creating
locks or publishing touched records. Both retry selection and bound status require a nonempty verified observation
before classifying a completed handoff as a scope-reconciliation failure.
Supervisor status preserves the reconciliation budget and unregistered-path diagnostics when attempts are exhausted.
Snapshot capture and verification stream files but can still be expensive for large repositories.
Each retry binds the preceding decision and locked source snapshot to its phase; `agent_implementation_proof.py`
replays the chain and the final handoff. New first-touch files retain their prepared baselines. Explicit author
blockers do not consume technical retries and partial edits remain in place when the retry budget is exhausted.

`archive_coverage.py` revalidates the certificate's repository histories, current source and sealed acceptance
evidence, then validates a proposed whole-plan inventory against the exact approved plan, certificate hash and
the resulting accepted criterion IDs. A checker must attest to inspecting
the whole plan; the validator cannot infer that the inventory is exhaustive. The internal
`autonomous_archive_review.py` obtains and seals this independent inventory after a completion certificate;
the scheduler invokes it for ship runs. A version 2 whole-plan report may distinguish the original request's selected
scope; if every selected requirement is verified and only out-of-scope items remain, a sealed pointer permits
revalidated scoped completion without archiving. `auto` and direct `status` both replay the checker operation and
completion evidence before reporting that success. A pending version 1 report is retried for scope-aware coverage
within the original technical budget; it cannot establish scoped completion by itself. When whole-plan
coverage is complete, `archive_preparation.py` stages a write-once rebased plan and preparation record, refusing
stale evidence and destination conflicts.
`archive_indexes.py` scans allowed project and repository Markdown files without entering excluded or internal
run directories, records ambiguous mentions, and stages immutable baselines and previews for candidates.
Its content-addressed inventory is recomputed on re-entry and does not edit the live referring documents.
UTF-8 and BOM-marked UTF-16/UTF-32 indexes preserve their encoding and byte order in the preview. Markdown files
larger than 32 MiB are scanned and transformed incrementally; unsupported encodings and individual lines longer
than 4 Mi characters are recorded as unresolved. Transient directory and file replacement races are retried up to
three times. Plan and index previews are content-addressed so a changed renderer can prepare new artifacts without
rewriting an earlier run's evidence. Whole-plan coverage records use the same principle; existing unversioned
preparation records remain readable.
`archive_index_selection.py` validates a complete classification of an inventory and rejects stale candidates,
unresolved updates and decisions without their bound baseline. `autonomous_index_review.py` binds the independent
checker to the inventory and snapshots, revalidates the completion and re-scans before sealing its decisions. Attempts
across changed inventories share the same bounded technical retry budget. `archive_transaction.py` journals the
selected writes, publishes the archive and indexes under repository locks, and records readiness before removing
the live plan. `archive_index_swap.py` atomically exchanges selected indexes and preserves their previous versions;
the original plan is moved with an exclusive rename to a recorded backup. These operations require filesystem
support for exclusive renames and atomic exchanges. A transaction-owned plan witness is retained in run history,
or beside the destination when run-local placement is unavailable, so cleanup never deletes a concurrently replaced file.
`archive_certificate_guard.py` rejects writes that would invalidate certified source, checks,
deliverables or recorded dependencies. `archive_evidence.py` independently replays both checker operations and
the frozen `plan_links_v1.py` renderer; `archive_history.py` permits a missing live plan only when those checks
and the recoverable transaction validate. Before final publication, selected indexes must still match their reviewed
previews. After final publication, status checks the sealed transaction, snapshots and preserved originals without
requiring the live indexes to remain unchanged; subsequent index edits are normal project work.
Do not change published v1 renderer bytes: add a new version instead.
Unresolved references, unsupported sliced dependencies and writes that would stale certification remain blocked.
New multi-repo proposals receive the caller-owned `initialize_all_repos` policy: the scheduler initializes and
captures every repository before starting implementation in any of them. Missing initial state discovered after
work started is a blocker, not a new baseline. Historical contracts keep their previous scheduling behavior.
`init-run --autonomy-bootstrap-sha256` can record that digest in immutable run metadata without changing legacy
initialization; recording it alone does not publish or validate a contract.
`prepare` also records the original authorization and timestamp in that metadata, so a retry after run creation
but before candidate publication can reconstruct the same binding without rewriting history.
`ship_run.py prepare` accepts `--workflow`, `--run-dir`, `--proposal`, the exact `--request`, explicit
`--authorization` and `--approved-at`, caller-owned `--repositories` JSON (`[{"id":"...","path":"/..."}]`),
caller-owned `--read-policy` JSON (`{"read_excludes":{},"inherited_read_policy":null}`), and for ship
`--plan-path`. It independently resolves review rubrics, creates or rejoins the bound run and publishes the
candidate. It validates the draft and original plan bytes before creating a new run, then repeats validation
against the published snapshot. It does not itself derive the proposal or replace the existing skills. Test idempotence,
concurrent preparation, excluded inputs, existing unbound directories and changed plan bytes.
`ship_run.py launch` accepts the same inputs plus `--host` and `--executable`, and starts or rejoins the
controller. A new run checks the executable before creation; an existing controller retains its saved host
configuration. Repeating the same request with a later authorization timestamp preserves the original binding.
Before creating a new run, preparation checks related work-item identities. It returns an existing autonomous
contract only if the user input, semantic contract, policy and sealed original scope match unambiguously;
multiple, legacy or differing histories require the existing continuity procedure. Test tampered pre-start
scope, mismatched requests and the absence of a duplicate directory. Exact matching legacy run descriptions
without work-item IDs are treated as ambiguous; this cannot discover missing or semantically related histories
whose descriptions and identifiers differ.
The proposal JSON contains `schema_version: 1`, `source_sha256`, `contract` and `scopes`, with an optional
`slicing` array naming repositories for independent slicer proposals. It can also include `slicing_required` as a
subset when the user explicitly requires those repositories to
be sliced; planner revisions cannot remove it and the slicer cannot select an unsliced execution for them. The source
hash is over the exact approved plan bytes for ship or UTF-8 bytes of the original request for fix. `contract`
contains the normal domain criteria, checks, prerequisites and stable `budget_work_items`; caller-owned
identity, autonomy, policy, repo mapping, rubrics, plan paths and read exclusions must be omitted. `scopes`
maps every authorized repo to `scope`, `source_scope` and `excludes` path arrays. A changed candidate cannot
replace the original run.
`autonomous_schedule.py` selects supported initial implementation, pre-review, review, repository review-repair and gate steps from audited state and binds a
non-resetting deadline to the original run metadata. `autonomous_supervisor.py` runs that partial scheduler in a
detached process with status and graceful-stop primitives; a stopped controller leaves guarded work running for
reconciliation on resume. At the run deadline a guardian terminates repository-locked process groups, records
whether force was required and holds locks until they exit. The detached supervisor's independent guard also
terminates a stuck controller and its synchronous helpers.
It retains a process-group anchor and an inode-bound guard lock through cleanup, preserves separately guarded operations and
records a truthful stopped or blocked status. An unexpected controller exit is recorded and restarted through
the existing state-bound controller recovery budget. Unexpected guard exits use a chained run-wide technical retry budget;
an emergency guard retains the lock and stops the controller if rearming fails. Test hung helpers, descendants
ignoring termination, unrelated processes, start/stop races, guard crashes, budget exhaustion and legacy configs.
The active host agent follows the protocol's blocker diagnosis procedure before escalating a stopped controller:
it inspects evidence, makes an available authorized correction, and resumes the same run only when the blocking
condition changed and the worker status permits it. This procedure does not run in the detached supervisor.
`agent_operation.reported_blocker_reason` extracts a reason only from a completed, observed incomplete response;
review and supported repair steps carry it into status without changing their retry or evidence decisions. Exercise
malformed and interrupted observations as well as real blocked reviewer and author operations when changing it.
`status_diagnosis.py` projects the recorded status and counters for the CLI without modifying run state. If budget
auditing fails it reports the error and requires evidence inspection, retaining observation for active operations;
an unauditable recorded completion is reported as uncertain. `auto-status` binds controller
observation and budget diagnosis to the same selected contract bytes and inherited policy, including legacy
responses; failed binding or a failed completed-result audit requires reconciliation instead of completion.
Guard recovery adapters against read exclusions
before importing them. Status must not suggest new work after an expired or invalid recorded deadline, even when
an available recovery budget would otherwise suggest recovery. Active operations still require observation. The
retired slice-author evidence test exercises public `status` against a persisted supervisor result and public
`auto-status` against a journaled bootstrap response. The bootstrap response is simulated in this test; the
separate end-to-end bootstrap tests cover actual workers. The bootstrap can locate and revalidate a recorded
controller using hash-verified output after a confirmed worker exit.
New bootstrap requests declare target receipt protocol 1 in the bound configuration. The worker flushes a
request- and contract-hash-bound receipt to captured stdout after preparation or adoption and before controller
control. After confirmed exit the reader authenticates both captured streams and the original request, validates
the receipt and contract, and independently observes the selected controller; adoption can select a different
run from the requested path. A receipt is only a locator, never proof of start or completion. Conflicting or
missing evidence remains uncertain. Historical workers retain their original single-response format. Reconcile a
nonzero bootstrap exit before retrying: the worker may already have started a controller.
Controller startup requires the selected contract to retain all request read exclusions; an adopted contract
that does not retain them is blocked before publishing a receipt or controlling the run.
New scheduler-bound recovery probe tasks keep the original run deadline across a controller restart; the operation
guardian applies the separate ten-second execution limit after locked preflight. An existing worker request or
uncertain operation must never be treated as an unstarted task. Previously recorded tasks with a shorter deadline
retain it and remain blocked if it expired before launch.
Detached process groups and partial edits
still require separate recovery. Verified fixes and eligible whole-plan ship runs can publish and reconcile their
completion evidence; other lifecycle stages remain to be implemented.
`autonomous_slice_repo_repair.py` coordinates supported post-integration repo findings: routing and authorization
are bound to the reviewed state; `slice_repo_repair_reservation.py` reserves one repo pass before edits; checkpoint,
author, retry and finding modules preserve source and evidence; dependent slices repeat their checks and review;
and `slice_repo_repair_recovery.py` reconstructs the repo transition from accepted histories. Test real author
operations, restart and retry boundaries, registered partial edits, stale evidence, reservation races and tampering.
For new review findings in an owning slice, `slice_followup_refresh.py` binds a verification-only task to the
original author and reservation; audit the refreshed finding evidence and separate slice and repo budgets.
`slice_repo_final_refresh.py` binds the last author's verification-only task for multi-author repairs to the
combined source while preserving each earlier author's audited handoff. `slice_repo_scope_reconciliation.py`
binds supported non-Git partial edits to a full pre-dispatch inventory, original registered paths, the observed
author, sealed retry history and unique slice ownership. The original author must adopt recognized work; audit
the adoption, expanded slice acceptance and recovery-bound repo scope, including tamper and restart cases.
Test a file that existed before the run and an external modification between attempts; retain the initial
baseline and reject the changed retry source without overwriting it.
Test the default inventory policy in both Git and non-Git projects: the policy alone must not trigger a non-Git
scan for Git, and dependent checks must use the current authorized integration source.
For Git, test the sealed initialization record with empty and nonempty ignored additions, preserved existing user
files, ignored new files, tampered baselines, unobserved operations, restart and independent review. Baseline
storage and validation are limited to readable approved slice scopes; old runs without the proof do not acquire one.
Exercise both a technical failure and a completed handoff with unregistered edits, including independent retry
budgets, replay of the actual author result and fresh validation for Git and non-Git sources.
Test recognized unregistered deletion with the original preserved content, stale originals and tampered backups.
Unknown or shared owners, unfamiliar work and stale evidence remain blockers. A later
review-fix by the last writer refreshes all original findings again; historical follow-ups retain their recorded scope.
Unexpected controller exceptions use `controller_recovery.py`: append-only, chained diagnostics and the
authorized technical retry limit are keyed to a double-observed lifecycle-state anchor. Reported blockers are
not retried, and source changes without a new lifecycle state do not reset this allowance. The detached bootstrap
uses `bootstrap_recovery.py` for bounded retries of unexpected preparation exceptions, preserving its original
input, authorization, proposal revision and deadline. Test re-entry, exhaustion, state changes, orphaned temporary
files, exclusions and symlink refusal.
Autonomous contracts require local check-input bindings. Both check runners seal the input registry, snapshots
and execution reference; current proof and completion reject changed inputs while historical audit checks the
original sealed snapshots. Older contracts without this policy retain their original validation behavior.
The experimental controller binding handoff identifies the check runner by its command path; that does not pin
the runner or its imported helpers against replacement. Do not rely on this handoff as an integrity boundary or
merge the experimental implementation until the runner and its transitive dependencies are bound to independently
verified bytes and replacement races are covered by tests. A missing historical worker binding also cannot by itself
distinguish an old operation from a stripped new binding; such an operation remains blocked pending trustworthy
provenance and reconciliation.
The experimental `auto-status` binding guards the helper directories against the inherited and selected contract
policies, rejects immediate Python module symlinks and reports enumeration failures before loading the supervisor
or diagnosis, and avoids that load after a controller observation error. The directory-wide guard conservatively
blocks even an unrelated excluded helper; refine it only with a complete and independently verified import
dependency graph.
Before importing bootstrap, `auto-status` now checks the supplied policy against both helper trees using a
conservative preliminary guard. It rejects symlinked policy roots and helper paths, including otherwise permitted
ones, rather than resolving them at this early stage. It also rejects potentially aliased path suffixes, so an
unrelated exclusion such as `scripts` can prevent observation. On macOS, an exclusion named `private` can also
collide with the system `/private` path even when the excluded repository entry is unrelated. The guard runs inside
`ship_run.py`, which Python already opened before receiving the policy. A policy excluding the entry point requires an earlier host
boundary; the guard cannot retroactively protect that read. Do not merge this experiment until the entry point and
all transitive imports are covered by an independently established policy boundary and replacement races are
addressed. Hash checks before and after diagnosis
also do not exclude an uncooperative transient
replacement; the stronger replacement-excluding boundary described below is still required.
Status may reconcile a stale phase observation only against a currently inspected operation with its original
controller binding. A separate bootstrap observation remains active even when its contract path, contract hash
and phase ID match: those fields do not independently identify the same controller instance. A future join proof
must bind the authenticated bootstrap attempt and its captured response to the actual supervisor lock identity,
controller generation, selected contract and worker intent, and verify that binding across restart before clearing
the second observation. Until then, retain it and require observation rather than inferring a duplicate.
Unbound direct `status` does not recover the original inherited controller policy and hash. Bound `status` accepts
the host-retained contract hash, controller configuration hash, repositories and read policy together. It can
reobserve a sealed empirical preflight or an unavailable dependency of a failed repository check under the original
worker, repository, gate and run locks; other saved worker observations remain conservative. The host must retain the configuration hash returned by `start` or a verified
bootstrap start response, rather than deriving it later from mutable run files. The focused
`test_status_cli_rejoins_finished_worker_with_original_binding` still records the general unsupported case as an
expected failure. The interpreter opens `ship_run.py` before its preliminary guard; an earlier host boundary remains
necessary for a policy that excludes that entry point.
Independent review also found that direct `resume` supplies no separate inherited policy, and the saved supervisor
configuration does not retain one. The parent can read the contract and controller artifacts and modify controller
files before comparing the saved configuration and before a worker validates its binding. Direct status, resume and
recovery reject a `contract.json` that is already a symlink; stop retains its historical behavior. Focused tests cover
that retargeting for resume and both recovery commands.
This check is not atomic with the subsequent read and does not establish the inherited policy or prevent parent-directory
replacement. For an unchanged
bootstrap target, its declared policy retains bootstrap restrictions, but it does not protect the initial contract
read against this retargeting. The direct entry point needs the original authenticated policy before it opens any
protected input or performs control side effects. Do not merge until this is enforced and tested end to end.
The symlink tests do not establish protection against other aliases or replacement between validation and use, nor
do they establish that either recovery command can safely continue a historical controller without its original policy.
One possible future direct-control interface accepts the original repository mapping, inline read policy and a
bootstrap reference from the supervising host. The host must supply an authoritative original policy; a policy
read from the run cannot authorize the reads used to discover it. The entry point must enforce that policy before
resolving aliases or opening any run, bootstrap, helper or lock path. Only afterwards may it compare the supplied
inputs with the guarded bootstrap configuration and operation evidence, establish the selected contract hash,
and carry that exact policy and hash through status, resume and recovery. A record's hash can establish consistency
with the supplied inputs; it is not an independent trust anchor against wholesale replacement of run evidence.
Where legacy evidence does not unambiguously connect the caller's policy and bootstrap to the target, require
reconciliation without fabricating a receipt or starting a replacement run. Preserve existing preflight markers,
retry accounting and historical validation when threading this binding through `recover-preflight`.
Bound `status`, `resume`, `recover` and `recover-preflight` implement part of this interface using caller-retained
contract and controller configuration hashes, repository mapping and policy. Bound `resume` supports recorded
preflight corrections, confirmed unavailable pre-review/gates dependency corrections and an orderly stopped
integrated-slice attribution observation without read exclusions; other causes still require reconciliation.
The host must guard the entry point itself before Python opens it, and path identity must remain pinned across
validation and use. Test caller policy mismatch, aliases and symlink swaps, multiple matching histories, missing
receipts, contract replacement, live workers, old preflight records and exhausted budgets before enabling more paths.

The bound recovery interface accepts these inputs as one caller-owned selection:

| Input | Purpose |
| --- | --- |
| Absolute contract path and original SHA-256 | Select the same run and contract bytes. |
| Original controller configuration SHA-256 and repository mapping | Bind the target to the selection retained from the original start or verified bootstrap response. |
| Original read policy, including inherited exclusions | Enforce the caller's restrictions before opening protected paths or importing helpers. |
| Blocker ID and description of the concrete correction | Select the recorded cause and the change to be independently observed. |

The host must supply these inputs from its active supervision context; a copied run record alone cannot authenticate
them. Bound `recover` checks that the saved controller status names the blocker, holds the controller locks and
rechecks the original configuration, deadline and stop request around the ledger operation. It returns uncertainty
instead of waiting for a busy recovery lock while holding those controller locks. A successful response identifies
the reservation, observation and used and limit counters; status supplies the broader diagnosis. An unconfirmed
worker, changed identity, inaccessible evidence or exhausted deadline requires reconciliation. Bound resume revalidates
recorded preflight and unavailable pre-review/gates dependency corrections before launching the original controller.

Internally, `autonomous_bootstrap.status(..., expected_target=(contract_path, contract_sha256))` now requires a
matching authenticated bootstrap target receipt before opening the contract for controller observation, including
reconciliation paths. The caller must still guard imports and supply the original trusted policy and target; this
selection mode does not pin directory identities across the subsequent action or enable the public CLI.
An observation-only continuation for a possibly live failed check or attribution worker must retain its repository,
stage, phase, state and evidence binding and re-observe that exact operation. It must not call the general scheduler
while the operation remains unresolved: the scheduler may otherwise select a different action when state changes.
Missing or changed task, intent, binding or evidence requires reconciliation, not a new dispatch. Before returning
to normal scheduling, independently validate the terminal operation evidence and current lifecycle state again;
retain possibly live observations on stop or deadline and do not charge a technical retry for polling. The active
supervisor implements this loop only for a selected integrated-slice attribution with its original deadline and
without read exclusions. It stops conservatively for exclusions because the helper's transitive imports are not yet
fully policy-audited. Before dispatch and before each observation, it records the original operation and requires
reconciliation if interrupted; the guard also inspects attribution operation records when the status is missing.
Inaccessible records remain possibly live. Direct start refuses an unreadable or invalid status and a missing status
if the controller configuration exists, unless the launch fence confirms cancellation or failure before dispatch.
If status is missing, start and status scan attribution names in operations and telemetry under the available policy;
matching or inaccessible evidence remains uncertain without reading unbound operation contents. The scan cannot
establish an unavailable original policy or identify every other kind of worker.
Start, status and stop do not recreate a missing guard lock when saved status or configuration indicates an existing
controller. Stop also does not recreate its missing controller lock; both retain any readable status for reconciliation.
Start does not recreate a missing control lock when other controller evidence survives.
An existing controller lock without its guard also requires reconciliation; observing or stopping it does not
create a replacement guard, and a first start does not adopt a lone controller lock.
Without the original controller configuration and guard binding, a free replacement lock does not prove that the
historical controller has stopped. Such records require reconciliation rather than an automatic restart or a claim
that the controller is inactive.
Start, status and stop retain an opened guard lock and recheck its identity before launch or response. These checks
do not prevent an uncooperative replacement immediately after the final check; do not treat them as a complete lock
identity guarantee or merge until the launch and response paths address that publication boundary.
Stop snapshots the configuration and guard binding and checks their presence and bytes again at its publication
callback. If publication or a later verification fails, its response reports whether a stop request may already exist.
First-start validation retains the control lock but releases the request lock. Stop can record its request while
validation runs; the starter reacquires the request lock and checks for that request before creating controller
locks or launching a process. A confirmed first-start cancellation is recorded against the stop request, existing
deadline binding and control lock; if no binding exists yet, the original run start still determines the deadline.
The same run can then be started again. Known prelaunch validation errors leave the controller unstarted.
Before `Popen`, start also rereads the saved status and refuses launch when it changed or became unreadable,
retaining the previous readable observation for reconciliation. This does not pin the status against a later replacement.
A saved controller result with a worker observation requires a current check under the original trusted binding
before restart. Scenario and static-check workers whose launch lacks an intent retain an unavailable observation.
The launch fence records an intent before spawning and its outcome after dispatch, confirmed cancellation or a known
failure before process creation. An unresolved intent prevents a duplicate launch. A bound resume can reconcile it only after revalidating
a supported preflight or dependency correction against the later controller result. It relies on the trusted operations namespace; it cannot detect deletion of its last entry.
Confirmed spawn failures consume the existing state-specific controller retry budget and keep their recovery evidence;
an exhausted budget prevents another launch. A lost or ambiguous launch response remains unresolved.
Bound `resume` may rejoin an orderly stopped attribution observation with the original policy, contract and controller
binding, provided there are no read exclusions and the original deadline remains valid. It observes the selected
operation only; an interrupted dispatch or ambiguous operation still requires reconciliation. Direct start cannot
authenticate that selection. Unsupported or uncertain operations require reconciliation.
For an initial whole-repository author or reviewer, bound `resume` can reobserve a stopped operation or its recorded
interrupted dispatch under the retained selection. It cannot dispatch another worker while observing that operation; it validates
the published handoff and original deadline before continuing. Missing or unverified operation evidence remains uncertain.
Bound `resume` also reobserves recorded slice implementation, review, repair and checks, and repository preflight,
pre-review, gates, assessment, review-fix, static checks and scenario observations. The supervisor checks the selected
task, scope and operation under the original binding, persists an observation marker, and returns to the scheduler
only after confirming termination. `test_slice_resume_unit.py`, `test_slice_resume_real.py` and
`test_operation_resume_real.py` cover operation identity, live and completed workers, controller loss, missing slice
history and a repository check. An unavailable observation does not authorize another dispatch or reset a budget.
The experimental attribution helper accepts `observe_phase_id` and `failed_phase_id` together to inspect one
already recorded attribution without invoking the gate scheduler or starting a replacement worker. It reconstructs
the failed check from its selected task, bound operation, phase boundaries and per-check evidence before comparing
the original attribution task. When the original worker has a confirmed terminal result, it can publish a missing
phase-end from the original task, dispatch and phase start before publishing attribution. Phase publication takes
the repository and failed-check boundary locks, then nonblocking gate-selection,
applicable anchored recovery-history and run locks; contention or a missing recovery lock requires reconciliation
without recreating it. Attribution publication also takes the repository, gate-selection, applicable recovery-history
and run locks. Both recheck repository lock identities, current worker binding, source, selected check,
sealed bytes and original deadline at the publication boundary. Both publications also serialize with a supervisor
stop request. The caller must retain the original binding and stop on
changed or unauditable evidence. This internal interface is not a public resume command and does not itself run an
observation loop.

The internal atomic state writer and phase recorder accept a `before_link` callback for this purpose. The
callback runs after the temporary bytes are written and before the exclusive link; an exception leaves no published
destination. It does not acquire or authenticate locks, pin the selected evidence, or enable phase recovery by
itself. A caller must hold the run lock and all other applicable locks, establish their identities and revalidate the
original binding in the callback.
The optional `lock_deadline` bounds the phase recorder's wait for the failed-check boundary and is checked again
after the caller's callback, immediately before publication. A recovered review phase also rechecks its original
autonomous deadline there. These checks do not replace the callback's validation of the binding and evidence.

`ship_run.py start/status/stop/resume` exposes those primitives for a prepared contract. Start requires an
identified host and executable; resume reuses the saved configuration. Test control from separate processes,
including an in-flight operation and an invalid host executable. The first start also checks and, when needed,
syncs managed model adapters before the controller starts; resume can first reconcile already-running work.
`ship_run.py recover-preflight` records a separately budgeted recovery request after an environment correction.
Direct resume requires reconciliation for a saved bound worker observation. Bound resume accepts the host-retained
contract and configuration hashes, repositories and read policy, revalidates a recorded preflight or unavailable
pre-review/gates dependency correction, and continues the same run without changing historical recovery records or budget rules.
New bound preflight workers retain the original operation-lock inode and record its contract hash in
`worker_lock_identity`. The worker request and intent seal the record; observation, pre-intent retirement, result
publication and recovery revalidate it under the original policy. A partial identity requires reconciliation and
cannot be retrofitted to establish the identity of a historical worker. The identity alone does not authorize
resume or prove process completion. Dispatch conservatively rejects exclusions within the helper trees until their
full import graph can be guarded more narrowly.
Separate path checks are not an atomic filesystem snapshot against an uncooperative writer; a production caller
must establish the necessary trusted namespace and repeat validation at its publication boundary.
`test_bound_preflight_recovery_resumes_same_controller_and_rechecks` exercises that preflight path.
The dependency recovery ledger joins the reservation for the same blocker if its result is published after the
request begins observing the ledger, even if the lock is free by the time it tries to acquire it. Test that an
unrelated lock holder does not cause a stale result to be joined, a later correction can still consume the remaining
allowance, and different blockers never join each other's reservations.
Bound recovery also carries controller-lock contention into this decision: a caller that waited behind another
controller request cannot spend another attempt when that request just completed with an unsuccessful result.
When a contended lock has an already completed unsuccessful result and the holder cannot be identified, report the
recorded result as uncertain without reserving another attempt; after inspection, a later noncontending correction
can use the remaining allowance. Pending work for another blocker takes precedence over that ambiguity.
Publish recovery requests and results through the locked operations directory, checking lock identity at the link
boundary. If the lock changes after publication may have happened, return an uncertain publication and retain the
record for audit; never tell the caller that the budget definitely remained unused. Do not recreate a missing
serialization lock during recovery, even for an older observation; preserve that history for read-only audit.
The bound `recover-preflight` CLI takes the host's independently retained contract and configuration hashes and
original repository mapping and policy. It holds controller, control and guard locks while recording a correction;
the recovery boundary retains every affected worker, repository, gate and run lock and checks the original deadline
at publication. The unbound CLI refuses controller evidence, so historical controller recovery without a retained
binding remains a compatibility gap. Test excluded task paths, busy locks, stop requests and changed contracts before
publication, and confirm concurrent and old markers rejoin without rewriting them.
`test_bound_preflight_recovery_resumes_historical_worker` exercises the bound CLI against a historical worker
without a worker-binding seal, rejoins the existing recovery and resumes the same controller for its recheck.
The dependency-recovery ledger also accepts that policy and hash. Live recovery and continuation require matching
worker bindings for the recorded observations, including an already published result; historical audits continue to
validate the original sealed evidence. Bound `recover` guards helper imports and serializes its mutations with stop:
it releases the request lock during evidence inspection, then checks stop and the original binding while holding the
request lock at each request, probe-task, worker-dispatch and observation publication. A caller must still guard the
entry point itself before Python opens it.
For a bound reviewer pre-intent retirement, status can recommend recovery only after revalidating the retired
launch, its binding and the unavailable host observation under the recovery-ledger, repository and run locks.
The first before-observation prepares the ledger lock and its hard-link identity anchor; status opens existing ledger
and repository locks read-only and requires evidence inspection if either is missing. Once recovery history may exist,
neither an active supervisor nor `recover` recreates a missing lock. A lock without its original anchor also requires
reconciliation, including a lock from an earlier experimental version. The operations filesystem must support
hard links; inability to create the anchor leaves recovery uncertain without launching another probe. A blocked
supervisor does not revisit the observation automatically. Bound `status`, `recover` and `resume` revalidate a
retired initial-author or reviewer launch and its correction under the original controller selection; there is no lock-reconciliation
command. An unbound direct status still requires evidence inspection; it does not reconstruct
the original policy from those records. The auto-status integration test exercises its controller binding with
bootstrap status stubbed; a complete bootstrap-to-controller test is still needed.
For opted-in empirical repository checks, `recovery_probe.py` journals bounded before/after dependency
observations and `recovery_ledger.py` serializes run-wide recovery reservations. `ship_run.py recover` rejoins a
pending reservation; a confirmed correction permits a fresh check whose transition seals its full evidence.
Test concurrent requests, exhaustion, unchanged conditions, missing results, deadlines and altered evidence.
New and pending repository-check recoveries, and live authorization of a later retry, require the original failed
check operation to have a confirmed result. Historical replay remains independent of that live check.
The installed-controller integration exercises a corrected gate through a test-only supervising host that verifies
bootstrap evidence and passes the selected policy and contract hash to internal recovery and resume APIs. It also
checks a lost worker separately. This fixture is not a supported public control interface.
Status takes a nonblocking shared observation of an existing recovery lock while auditing its history and pending
operation. A busy
writer prevents the status from claiming a complete budget audit; status does not create an absent lock. This
snapshot does not authorize publication or resolve replacement of the lock by a non-cooperating process.
`scenario_recovery_probe.py` applies that journal to the recorded initial or final scenario while holding every
participant lock. Scenario retry selection and historical selection audit retain both observations and the
original multi-repository state binding. Bound status reobserves the blocked scenario and its unavailable dependency
under their original bindings and participant locks; bound recover and resume use the existing recovery ledger.
The installed initial- and final-scenario integrations test concurrent recovery and continuation through the same run.
The ledger checks the original scenario operation before a new correction and before its after-probe; scenario
preflight still validates the task and sealed outputs under the participant locks.
`author_host_diagnostic.py` reports a live executable observation bound to an exhausted, retired initial-author
or repository-reviewer launch. It is not an immutable recovery record; its diagnostic does not establish causation or grant another
attempt. `author_recovery_probe.py` separately journals the unavailable and corrected executable condition, and
`author_recovery_proof.py` validates the shared recovery ledger and seals it into a later implementation. Retry
accounting includes prior technical and scope categories; audit uses the caller's inherited read policy and the
recorded interpreter. Exercise changed source, excluded paths, a busy worker or lock, mixed retry categories,
concurrent recovery, exhausted allowance and tampered observations. An unstarted before-probe must bind the
current interpreter; an after-probe must bind the sealed before command, never an unverified task's interpreter.
`reviewer_recovery_probe.py` and `reviewer_recovery_proof.py` apply the same ledger to an exhausted repository
reviewer launch, bind every extra retry before phase publication and worker execution, and seal the correction into
the independent review. Historical contracts without a recovery allowance retain their original retry limit.
For an integrated sliced repository, failed pre-review and gate checks dispatch an independent source-bound
attribution only after confirming the failed check result under the current controller binding. Missing or unverified
results require reconciliation; the attributed result bytes are sealed and rechecked at the worker's preflight
before it executes. Historical attribution audit retains its original rules. An existing attribution task or dispatch
whose prompt binds different evidence is reported for reconciliation without starting a replacement.
If the worker's preflight refuses dispatch, its operation remains in the immutable history and the phase is not
closed. A bounded same-run retry after that refusal is not yet implemented; do not delete the result or reset budgets.
`slice_failed_check_proof.py` reconstructs its response, original failure, accepted slice states and
retry lineage after later source changes. `slice_failed_check_authorization.py` binds the original authorization,
owner, narrow path scope and dependent order; `slice_failed_check_reservation.py` confirms the prior operations,
reserves the existing gate-fix budget and seals the settlement observations. Historical audit rechecks that evidence.
Some historical pre-intent retirement markers have no timestamp; their ordering relies on the immutable reservation
and its seals. A marker with a timestamp must not postdate the reservation.
`slice_failed_check_checkpoint.py` binds the reserved operation to the selected original author, source and
accepted sibling states, and rejects an out-of-order slice before publishing its checkpoint.
`slice_failed_check_dispatch.py` derives the task and prompt from that evidence while preserving the original
first-touch files. Its preparation also verifies the original author operation and current checkpoint before returning
the proposed assignment. `ship_artifacts.py init-task` validates the narrow task against that derivation.
The scheduler connects author dispatch, result verification and affected-slice rechecks, and validates
confirmed pre-intent retries against the original technical budget. For an exhausted failed-check author launch,
it reports the validated retirement evidence, diagnostic path and retry budget; a later recorded attempt
instead requires observation. It routes a confirmed repairable dependent recheck failure to that slice's original author and rejoins an
existing gate reservation only after verifying its original checkpoint and authority. Each distinct reserved failure
uses the existing gate-fix budget.
The protocol's existing process boundary establishes the exit of the guarded group, not of a descendant that
changed group or session. A bound prior direct check is settled after confirmation that its guardian group exited;
an unbound or uncertain check remains open. Sequential checks inside the same live author may continue after a
returned command, but the same command cannot be repeated without confirming the enclosing operation's exit.
`slice_failed_check_phase.py` validates proposed author phases against the checkpoint and prior retirement evidence;
it does not itself publish a phase or authorize an unconfirmed retry.
For an existing reservation, phase telemetry accepts only selected slice phases bound to that reservation's current
checkpoint, and sends review fixes to the recorded author. It refuses this path when read exclusions are present;
this blocks the reservation or dispatch of a worker.
To support that path, thread the caller's effective inherited read policy through the checkpoint,
reservation, authorization and attribution audits, including recursive history checks, and guard each dynamically
loaded helper before import. The existing helper chain can reload a contract without the caller's additional policy;
its current validation must therefore not be used as authorization to run an author operation.
Repository history audit currently refuses a failed-check reservation when its effective read policy has
exclusions, before importing the authorization helper. This conservative refusal is not policy propagation
through the remaining helper chain and must be replaced only after that chain is guarded and tested end to end.
The pending-reservation query likewise refuses a nonterminal run with any failed-check reservation history under
read exclusions, including a recorded recovery, because that recovery cannot yet be audited under the policy.
The attribution proof refuses inherited exclusions before contract validation. Declared-only exclusions still
require a policy-safe preliminary contract read, and nested lock derivation, agent task validation and transitive
recovery adapters need policy-bound filesystem access. Other callers must not treat this partial proof layer as
sufficient authorization for a failed-check writer.
Before loading the attribution and authorization chain, the scheduler refuses attribution when the effective policy
has exclusions, because the supervisor cannot yet reobserve that chain under exclusions. It reports uncertainty since
an earlier operation may still need observation. Supporting exclusions requires policy propagation and protected
helper imports through the complete chain, for both dispatch and observation.
For whole-repository pre-review and gates, retry selection reports the number of validated pre-intent retirements,
not the retry suffix: a successful dependency recovery can also advance that suffix. Attribution retains the failed
check's technical budget as separately labelled evidence, rather than assigning it to the attribution worker.
Slice pre-review selection also reports its validated technical attempt count; if the history cannot be rechecked
after a retirement, status requires reconciliation instead of publishing a stale counter.
The experimental `inspect_existing` authorization observer can compare an existing record with the bound contract,
original deadline and current histories and attempt to sync its files. Its output is diagnostic only: a process
that does not honor the cooperative locks can still replace an artifact after an identity check. It cannot resolve
an uncertain publication, clear the supervisor's reconciliation requirement or authorize a worker. There is no
CLI for it; do not connect it to resume until a replacement-excluding boundary and an auditable reconciliation
record have been implemented and tested.
The experimental publisher likewise depends on cooperative locks. Rechecking and syncing the named intent and
authorization reduces observable races but does not prevent a non-cooperating process from replacing either file
after the final check. It also cannot distinguish a first publication from loss of both publication artifacts
without an independent durable marker. Do not treat its result as authority for writer dispatch until both gaps
are closed and tested. A separate write-once publication boundary detects loss of the intent and authorization
while that boundary survives; it is in the same run storage and does not prove that all three records could not be
removed or lost together.
That preliminary read must bind the exact validated contract bytes to every later contract hash and retain the
identity of the run directory throughout validation. Reopening the contract for its hash can bind a different
snapshot, and resolving a parent symlink only once does not prevent subsequent reads from entering another run.
Exercise replacement of the contract and retargeting of its parent while validation is in progress before removing
the refusal.
Test unknown or shared owners, stale logs, concurrent reservations, exhausted budgets, mixed retry history and exclusions.

#### Future recovery interface

A future recovery provider should identify the original operation and its sealed intent, report whether it is
running, confirmed finished or uncertain, and retain the evidence needed to verify that observation after restart.
It must join concurrent requests and never dispatch a replacement while the original operation may still be active.
Any new recovery record must bind the blocker, previous state and operation to an independently observed change;
keep the original deadline, first-touch baselines, repair budgets and immutable history. After recovery, rerun the
required checks, review and assessment. An unavailable or unverifiable observation remains blocked. These are
requirements for future work, not implemented commands or permission to resume an unsupported operation.

Before a new autonomous reviewer dispatch, managed host role adapters are checked and regenerated on drift,
then checked again; model configuration errors remain visible and do not trigger a fallback model.
`autonomous_implementation.py` runs an initial unsliced author and records its task, observed identity, matrix
and named capsule through the normal transition; `agent_implementation_proof.py` validates and audits that
binding. Test both recovery and refusal of a forged or incomplete handoff. Technical author failures can be
retried within the authorized limit after a locked scope check, including reported interruptions and partial edits. Every retry binds the
prior decision and source snapshot; the implemented state seals the entire lineage. Test resuming an active retry,
newly prepared files, multiple partial attempts, exhausted budgets and changed retry evidence. A reported
substantive blocker remains visible rather than being classified as a technical failure.
`author_preintent_retry.py` records an absent initial author launch only after a locked source recheck, prevents
the retired operation from dispatching later, and binds its diagnostic and original task into the retry lineage.
Exercise retry exhaustion, source drift, mixed failures and historical evidence tampering.
`slice_author_preintent.py` applies the same locked retirement to initial slice authors; `slice_author_retry.py`
checks the retired launch alongside ordinary partial retries and binds the schedule and accepted sibling state.
Test mixed attempt order, source drift, Git and non-Git source, retry exhaustion and history tampering.
`slice_repair_preintent.py` retires an absent slice review-repair launch under the operation and repository locks;
`slice_repair_retry.py` binds that launch and diagnostic into the existing author and partial-repair lineage without
inventing a phase end. Exercise repeated unstarted launches, both orders of partial and unstarted attempts, source
drift, Git and non-Git source, budget exhaustion and historical evidence tampering.
`slice_gate_preintent.py` applies the same locked retirement to slice gate repairs, retaining the original gate
reservation. `slice_gate_retry.py` validates unstarted launches alongside partial edits and scope reconciliation,
with separate retry budgets; test source drift, tampering, both retry orders, exhaustion and independent rechecks.
`slice_plan_gap_preintent.py` retires an unstarted contributor only under the operation and repository locks after
checking both scoped and full source. `slice_plan_gap_retry.py` binds its diagnostic, author, checkpoint and prior
partial or reconciliation history to the replacement; test Git and non-Git drift, budget exhaustion, tampering,
mixed failure order and independent review and assessment.
For approved fix additions absent from a frozen schedule, slice integration creates only an unverified matrix row;
routing sends the assessed gap through the original authorized write scopes without inventing schedule contributions.
Integration artifacts distinguish amendment chains, and historical integration and routing reconstruct the criteria
effective at their original boundaries. Exercise added requirements, later additions, source scope and fresh independent
assessment before changing this behavior.
`slice_repo_preintent.py` retires absent sliced repository-review authors with a bound full source observation;
`slice_repo_repair_retry.py` seals their launch evidence into the author and reserved-pass chain. Test Git and
non-Git source drift, retry exhaustion, partial work, tampering and the subsequent independent review.
`autonomous_repair.py` runs a repository review fix only after the budget precheck, preserving resume versus
capsule rotation. Its bounded technical retries preserve scope-checked partial work when the author and end source
are observed and no completed or blocked handoff was submitted. `agent_repair_retry.py` checks failed host output;
`agent_repair_proof.py` replays every attempt and binds the prior decisions before accepting fresh finding proof.
`repair_preintent_retry.py` additionally retires an unstarted worker under the operation and repository locks,
binding the original session or capsule and source without inventing an observed author or a phase end.
Changed source after the recorded phase, unknown authors and unconfirmed scope remain blocked. Prepared new files
are included in the partial source observation only after verifying their first-touch and scope-journal records. `agent_repair_proof.py` binds the returned applied evidence and new capsule to the observed
phase. Same-session continuation binds the original author role snapshot, including inherited read exclusions.
Exercise repeated fixes, budget exhaustion, fresh review, worker loss and stale or forged artifacts.
`autonomous_gate_repair.py` handles supported unsliced empirical pre-review and gate failures using the separate
gate-fix budget and plan gaps using the review-fix budget; `agent_gate_repair_proof.py` binds the relevant
failure or assessment, observed author and resulting capsule. Pre-review repair also seals the runner operation
and output. Exercise multiple failures,
exhausted budgets, repeated repairs, worker loss, resumed authors and a subsequent independent review.
Workers confirmed absent before intent use the technical retry budget. `gate_author_preintent.py` binds each
retired launch, source, original plan and author context; historical proof checks the whole chain. Exercise plan-gap
and gate-fix budgets, resumed sessions, Git protection, source drift, tampering and repeated unstarted launches.
`gate_author_retry.py` also selects eligible unsubmitted partial attempts after checking their observed author,
scope and ending source. The retry decision and any preceding unstarted launch are audited with the final handoff;
reported blockers and completed handoffs are not treated as technical failures. Test mixed attempt chains and
preservation of protected Git content as well as later source drift. Historical unstarted gate authors created
before retry-source bindings remain auditable through their verified marker and prompt; newer attempts bind both.
The journal reserves an operation before starting its detached worker: repeated calls with the same request
rejoin it, while a changed request is refused. Test concurrent dispatch and inherited-lock validation.
The capsule helper's optional named output supports recovery after a partial publication; test that changed
source, changed author, and paths outside the task's capsule directory are refused.
`capsule_rules.py` is the shared source for draft fields and size validation used by both publication and
historical implementation-proof validation.
Repair evidence may claim a finding ID only from the task's current sealed review. Exercise repository and
slice histories, stale or foreign reviews, failed evidence and command binding when changing this path.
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
- `ship_run_checks.py` executes declared `argv` checks directly and legacy `command` checks through the shell,
  recording the real result and exact command identity. It must not convert a
  failure into a pass.
  Autonomous empirical prerequisites participate in preflight and use the same evidence and input bindings;
  the preflight report binds them to that attempt and the initial source. Static prerequisites instead use
  independent source-bound inspector evidence sealed in the same report.
  `scenario-observe` is a diagnostic-only operation: it retains source and input snapshots and classifies the
  declared symptom, but its observation alone is not lifecycle evidence. The scenario worker task
  rechecks every participant under exclusive repository locks; its validator checks the journal's output hash,
  retained artifacts and current declared inputs. The controller may retire a confirmed pre-intent worker
  failure under its dispatch lock and retry within the original budget; selected observations seal the full
  retirement chain. Uncertain workers are not retried; a confirmed exited process can instead recover a complete,
  hash-bound observation without inventing its missing worker exit code. Once all probes reproduce the expected symptoms, the
  controller revalidates them under the participant locks and publishes a write-once selection containing
  the operation and artifact hashes. Historical selection validation compares the original initialized states
  and sealed input snapshots; current validation additionally requires fresh source and inputs. Preflight
  validates and seals the complete selection into the ready state. A final source-bound probe is rerun after
  gates and materialized as empirical evidence for each applicable criterion. The checker receives those
  records and the final selection; its phase start hashes them and the checker operation proof requires the
  same paths and hashes in the bound prompt. Acceptance checks both operations and requires the selected
  empirical evidence in the checker response; verified state seals the complete selection and its artifacts.
  Completion status rechecks the source and declared inputs against the final observation.
  The source-bound `static-check` agent phase, dispatcher and response parser can observe declared static
  checks independently and record checker evidence. Autonomous preflight, whole-repository pre-review and gates
  combine source-bound static observations with executable checks and seal them into their respective lifecycle
  states. Local inputs are snapshotted before
  dispatch, named in the task and inspected sites, and rechecked while current. STORE input versions are
  observed before and after inspection and checked again when current evidence is used. Pre-review observations
  and gate observations also bind selected deliverables. Slice pre-review observations bind the slice state and
  full check scope. Static dependency rechecks additionally bind the authorized integration checkpoint,
  sibling histories and checkpoint source; test both repository-review and plan-gap recovery paths and reject
  altered checkpoints or provenance.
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
2. Wait for both required CI checks, merge the pull request with source branch deletion, verify the remote branch
   was deleted, and check out the resulting `main` commit.
3. The publisher verifies the commit is on the first-parent history of GitHub `main`, runs `make test`,
   creates an annotated tag, installs that tag in a scratch project, and runs `agent_models.py check`.
4. The publisher pushes the tag and creates and verifies the GitHub Release with `vX.Y.Z` as its title and
   the matching changelog section as its notes.

For a prepared, clean commit, the same publisher runs from the source root:

```sh
python3 -I -B .agents/skills/release/scripts/publish.py vX.Y.Z
```

Retry an interrupted publication from the same commit. Keep published tags and releases intact.
