# Test map

This is an investigation and migration map. Test modules can contain both component and integration cases;
classify individual cases by the boundary and assertions they exercise,
not by filename, speed, or whether they use a temporary directory. Do not remove or move a scenario based on
this table alone. For every candidate, identify its assertions and the tests that will continue to verify each
one before changing it.

## Current evidence

- Discovery after the scenario and static-check classification found 1,992 test instances: 249 unit,
  1,743 integration and none unclassified. This is a discovery snapshot, not an execution result.
- Five scenario observation decisions moved from `test_scenario_observation.ScenarioObservationTests` to
  `test_scenario_observation_unit.ScenarioObservationUnitTests` with the same method names and assertions:
  reproduction, launch failure and signal classification, shell launch failure, after-observation classification,
  and invalid probe validation. Six real-process observation cases remain in `test_scenario_observation`.
  Static result decoding is unit; the remaining newly reviewed modules use lifecycle state, filesystem,
  processes, or orchestration and are integration. The three modules with custom `load_tests` were reviewed
  using their explicitly returned cases, including inherited fixtures.

- Discovery in the `perf/test-speed` worktree found 1,887 test instances with no discovery errors. At that point
  240 instances were reviewed as unit and 1,647 as integration, including end-to-end scenarios; none were
  unclassified at this snapshot. This is a count of
  discovered instances, not a count of distinct behaviors. The
  counts are a snapshot and must be remeasured after changes.
  That worktree contained uncommitted changes at the time.
- After accounting for moved test identifiers, all 1,886 original instances remain discoverable, along with
  one new grouping test. Each is selected exactly once across the 128 CI shards. This checks selection, not
  execution or assertion equivalence.
  The grouping integration test also checks real discovery against a 128-shard, 32-bucket selection, including
  modules with custom `load_tests`; it does not execute those selected tests.
- The last completed comparison before updating `main` ran `make test JOBS=4`: baseline 1,876 tests in
  5,118 seconds, optimized 1,879 tests in 3,975 seconds; both had five skips and no failed groups. This does
  not measure the current worktree or prove a twofold speedup.
- In that worktree, `make test JOBS=4` passed 1,887 tests with five skips and no failed groups in
  4,484.47 seconds wall time (4,482.63 seconds reported for test groups). Source and test file digests matched
  the recorded run inputs. The earlier baseline used a different revision, so this is not a controlled
  before/after comparison and does not establish a current speedup.
- In that worktree, one local `make test-unit` run selected 234 tests and passed in 4.23 seconds wall
  time (3.08 seconds reported by the runner), using four jobs, before moving five further decisions to unit.
  This is a partial feedback loop, not a comparison with the full suite or a measurement of the current
  `make test` duration.
- In that optimized run the slowest **groups** included scheduler author/review/gates (505 s), plan-gap
  pre-intent recovery (503 s), amendment repair (437 s), completed Git deletion recovery (399 s), and detached
  supervisor recovery (365 s). The label identifies the first case in a group; it is not necessarily the time
  of that single test. Groups ran concurrently, so their times cannot be summed as elapsed time.
- A subsequent experiment added two boundary tests for plan-gap rejection scenarios. The original two cases
  completed in 234.40 s as one group in a separate copy; the replacement two ran in 0.15 s as one group, or
  0.16 s when split and run in reverse order. The original end-to-end cases were restored pending an assertion
  audit, so these measurements do not imply a current speedup. Those are local, single-run measurements, not a
  full-suite benchmark. A previous full `make test` was interrupted before the completed run reported above.

## Intended levels

| Level | Responsibility | Boundaries and isolation |
| --- | --- | --- |
| Unit / component | Branches, validation, retry budgets, transition decisions, classification, and invalid inputs. Start at the component responsible for the behavior. | Use narrow doubles where external behavior is not under test. A real temporary file can be appropriate. Each case owns its inputs and mutable state. |
| Integration | Interaction with real filesystem, Git, subprocesses, locks, process supervision, CLI, install layout, serialized evidence and history. | Exercise the real boundary and observable outcome. Use a fresh temporary project and independent processes where these are part of the contract. |
| End-to-end | Representative lifecycle across controller, author, review, gates, independent assessment and final validation. | Preserve real handoffs and artifacts across the relevant phases. Keep representative successes, failures and recovery paths; vary conditions at lower levels when they do not require the whole lifecycle. |

An integration test is not automatically redundant because a unit test covers the same branch. In particular,
real process lifetime, lock races, symlink handling, sealed evidence and historical verification cannot be
established by a mocked collaborator.

## Coverage map and candidates

The reviewed unit registry includes plan-gap routing, checkpoint, gate dispatch, freshness, journal, pending
work, author phase and recovery decisions, as well as link rewriting and retry classification. Their external
workflow collaborators are doubled and they do not establish the corresponding filesystem or process boundary.
`test_agent_command` is integration because it reads installed role configuration from real temporary files.
These classifications move existing tests between selections; classification itself does not remove cases or
reduce full-suite time. Removing unnecessary setup from decision tests can reduce execution time.

| Area and evidence | Existing examples | Keep at real boundary | Candidate for lower-level cases / open audit |
| --- | --- | --- | --- |
| Controller lifecycle and decisions | `test_autonomous_schedule.py` contains lifecycle cases; `test_autonomous_schedule_integration.py` contains real-boundary cases; `test_autonomous_schedule_unit.py` contains isolated decisions. | Ready → author → independent review → gates, failed review → repair → fresh review, completion with assessment and evidence. | Map each scenario's assertions before replacing expensive lifecycle permutations. The 505 s timing is a group, not a single case. |
| Plan-gap recovery and retry | `test_sliced_plan_gap_preintent_reproduction.py`; `test_slice_plan_gap_retry.py`; `test_slice_plan_gap_preintent_fast.py`. | Failed launch, a new attempt, author continuity, independent recheck and validated history; retain mixed-order recovery paths until their unique assertions have equivalent coverage. | New dispatch boundary tests cover changed-source and exhausted-budget cases. The original end-to-end cases remain until an assertion audit confirms real evidence/lock invariants are covered. |
| Slice integration, repo repair and source ownership | `test_slice_repo_repair_real_dispatch.py`, `test_slice_repo_completed_deleted_real.py`, `test_slice_repo_git_*_real.py`, `test_slice_repo_repair_*.py`. | Real Git and non-Git source capture, preservation of original user content, deleted/unregistered files, scoped author handoff, and history validation after tampering. | Identify repeated setup and distinct permutations of retry classification, file status and dispatch. Replace only after mapping real source/evidence checks to retained cases; Git and non-Git are distinct boundaries. |
| Added requirements and plan gaps | `test_sliced_amendment_gap_real.py`, `test_fix_requirement_amendment.py`, `test_slice_plan_gap_authorization.py`. | At least one end-to-end approved amendment → assigned slice repairs → independent evidence → history audit, including later history where required. | Map scope routing, missing authorization and invalid amended criteria to their direct validators. Verify no existing end-to-end variant uniquely checks post-amendment history before changing it. |
| Cross-repository observations and handoffs | `test_autonomous_schedule.py` cross-repository cases; `test_cross_repo_observation.py`; `test_workflow_evidence.py`. | Representative producer → consumer handoff, actual evidence binding, live producer drift, historical verification and inherited read exclusions. | The component tests already exercise forged manifests, source changes and read-policy markers. Compare their exact assertions against the controller cases; they do not by themselves prove controller wiring or concurrent behavior. |
| Worker lifecycle, deadlines and retry | `test_operation_journal.py`, `test_supervisor_deadline_guard.py`, `test_autonomous_schedule.py` deadline cases. | Real process groups, termination, ignored signals, locks, restart, stop/resume and ownership of child processes. | Pure deadline selection, identities and counters can use an injected clock or controlled observations. Do not mock the actual OS boundary in the tests that claim to verify it. |
| Bound repository-check recovery | `test_autonomous_schedule.py` and test-only `bound_recovery_host.py`; `test_autonomous_gates.py`; `test_autonomous_schedule_integration.py`; `test_slice_failed_check_attribution_real.py`; `test_review_preintent_retry_real.py`; `test_author_preintent_reproduction.py`. | Bootstrap receipt, inherited exclusion, concurrent recovery and resume, retained baseline, unconfirmed worker refusal, and public bound recovery of an unavailable dependency or retired author/reviewer executable. | Public bound resume revalidates recorded corrections or rejoins an orderly stopped attribution observer. The historical preflight test covers a worker without a binding through a passing recheck; it does not establish compatibility of the unbound CLI with controller evidence. |
| Evidence, history and tampering | `test_workflow_evidence.py`, `test_workflow_history.py`, `test_workflow_recovery.py`, `test_archive_transaction.py`. | Real artifact seals, independent acceptance, immutable historical state, tampering rejection and archive publication. | Separate validators and malformed-input matrices from end-to-end production of the same artifacts. Verify each replacement still tests actual serialization and hashes when those are the contract. |
| Paths, security and isolation | `test_guarded_resolution_fast.py`, `test_state_capture.py`, `test_non_git_inventory.py`, `test_installer.py`. | Real symlinks, guarded paths, read exclusions, process/file locks and isolated project state. | Move pure path selection and policy decisions down only when a separate real filesystem test retains the relevant race or exclusion guarantee. |
| Install, hosts and CLI | `test_installer.py`, `test_agent_models.py`, `test_test_grouping.py`. | Install/upgrade/rollback, pinned bytes, host script links, standalone isolated helper commands and CLI exit/output. | Parser validation and selection algorithms can be unit cases; installed path and subprocess semantics must stay real. |
| Reporting and configuration | `test_ship_report.py`, `test_ship_insights.py`, `test_ocx_models.py`, `test_workflow_contract.py`. | End-to-end report loading and user-visible output where file layout or command behavior matters. | Most parsing, aggregation, and error permutations are candidates for small direct cases; confirm behavior per test rather than labeling a whole module unit. |

### Amendment repair: scenario audit

`test_amendment_plan_gap_real.py` has three independently set up lifecycle cases. Their common path starts a
real author, runs pre-review and gates, registers an approved criterion, uses an independent checker to find
the gap, repairs source and validates the resulting history. They share setup code but do not share mutable
state. The observed 437-second historical group time is not the isolated cost of any one case.
The module now opts into one worker group per case, so the default parallel runner can overlap these independent
fixtures. A targeted three-worker run passed all three cases in 21.71 seconds wall time. This verifies that
particular concurrent run; the historical group time and that run are not a controlled comparison because the
revision and load differ.

| Case | Additional behavior exercised | Current decision |
| --- | --- | --- |
| `test_failed_amendment_is_repaired_and_independently_verified` | The criterion is added after gates; a failed empirical check is repaired, followed by fresh review, gates and independent verification. | Retain as a representative full lifecycle. |
| `test_unimplemented_mapping_is_repaired_and_independently_verified` | The criterion is added before review; a real matrix refresh records an unimplemented row, then repair supplies an updated matrix and the criterion is independently verified. | Retain until another real-boundary test covers the initial unimplemented matrix, replacement and subsequent assessment together. |
| `test_later_amendment_preserves_historical_repair_audit` | A second approval follows repair; it checks the chain, rejects tampered review counts, refreshes the matrix and proceeds to pre-review. | Retain until the later approval and history audit can be independently reproduced with real sealed artifacts. |

The three tests therefore cannot be replaced solely by the existing criterion and routing unit tests. A useful
next optimization is an independently created, smaller real-artifact fixture for the latter two cases; it must
verify the same approval chain, source and matrix bindings, tampering rejection, and state transitions before a
full-lifecycle case is removed. Cached mutable run directories or one test depending on another would violate
isolation. No such replacement has yet been established or timed.

The existing `test_matrix_refresh_phase_real.py::test_unimplemented_addition_stays_unverified` does cover a
real author response, the unimplemented row, matrix proof validation, pre-review, and rejection of a forged
verified row. It does not itself exercise the subsequent plan-gap repair and independent assessment of that
amendment. `test_fix_requirement_amendment.py::test_multiple_amendments_require_new_ids_and_preserve_chain`
checks registration of a later approval against real prior history, but it does not start from the
operation-bound repaired history in the third scenario. These tests are useful pieces of a replacement, not
evidence that either full scenario is already redundant.

### Custom discovery and parallelism backlog

Some long modules return multiple cases from `load_tests`, so the default runner conservatively places them in
one worker group. A source inspection found these candidates for independent grouping; this is not yet evidence
that concurrent execution is safe or that the default suite gets faster:

| Module | Cases or behavior to preserve | Isolation checks before opting in |
| --- | --- | --- |
| `test_matrix_refresh_phase_real.py` | Ten real author, refresh, retry and legacy-rejoin cases. | Each starts from its own lifecycle fixture; verify standalone, reverse-order and parallel runs, including source binding and retry evidence. |
| `test_autonomous_amendment_probe.py` | Seven assessment/check scenarios plus the Git ignored-file boundary. | Check Git and non-Git cases independently; validate retry history and user-file backups under concurrent workers. |
| `test_slice_repo_repair_plan.py` | Eleven real routing, ownership, source drift, reservation and historical evidence cases. | Verify each case creates its own accepted-slice history and preserves real file bindings in parallel. |
| `test_supervisor_deadline_guard.py` | Process-group termination, deadline, guard crash and recovery cases. | Check concurrent process discovery and cleanup against unrelated processes, and retain real signal and lock behavior. |
| `test_sliced_plan_gap_preintent_reproduction.py` | Failed launches, source changes, budget exhaustion and mixed retry order. | Verify the same source, retry and independent-checker invariants per isolated worker; these scenarios are intentionally not replaced by mocked boundary tests alone. |

An explicit `ship_test_independent_load_tests = True` opts a reviewed module into normal batching. Keep the
default conservative grouping until the checks above pass; real module and class fixtures still prevent splits.

### Scheduler module split

See [the scheduler audit](TEST-SCHEDULER-AUDIT.md) for the complete case inventory and its current boundaries.

Ten decision tests were moved unchanged from `test_autonomous_schedule.py` to
`test_autonomous_schedule_unit.py`. They already mocked history, validation and dispatch, but inherited the
full lifecycle setup, which created a project and ran model synchronization for each test. The new unit fixture
uses synthetic paths and a fixed time; the mock boundaries and assertions are unchanged. Real-boundary integration
cases now live in `test_autonomous_schedule_integration.py`; lifecycle cases remain in the original module, which
preserves explicit CI and dependent test references. Both use `autonomous_schedule_fixtures.py` for fresh state.

| Behavior retained in the unit module | Real boundary retained in the scheduler module |
| --- | --- |
| Initialize all repositories before implementation; block late initialization | `test_multi_repo_initialization_precedes_implementation_and_refuses_late_capture` checks decisions with doubled history and setup; full initialization and completion remain exercised by `test_auto_completes_two_explicitly_independent_repositories`. |
| Advance an independent repo; block unresolved cross-repo sync; reject stale source | `test_auto_completes_two_explicitly_independent_repositories` and the cross-repository lifecycle cases exercise real state and handoffs. The unit stale-source case checks routing, not actual source capture. |
| Validate supported handoff policies and avoid recapturing an active consumer | `test_auto_completes_consumer_handoff` and the producer-change case exercise real evidence and producer/consumer handoff. |
| Preflight a consumer after producer verification | `test_auto_completes_consumer_handoff` retains the real multi-repository lifecycle. |

For the seven selected tests on this worktree, sequential unittest execution reported 0.767 seconds before and
0.005 seconds after the split, excluding discovery in both cases. These are single local runs, not a benchmark
of the complete suite or CI, and they do not show how much the critical path changes. No lifecycle scenario
was removed. The three later unit cases took 0.344 seconds before and 0.001 seconds after, under the same local
measurement conditions. Test identifiers changed for the moved cases; the CI workflow does not reference those IDs.

### Slicer authorization

Slicer authorization and context comparison now use synthetic inputs and a doubled context builder in
`test_autonomous_slicer_unit.py`, without creating a project or synchronizing roles. The test rejects changed
authorization and changed context before creating an operation, and checks valid inputs reach that boundary.
Real context construction, process execution and source drift remain integration responsibilities in
`test_autonomous_slicer.py`. One local execution of the original case took 0.093 seconds; the replacement
took 0.001 seconds, excluding discovery. This does not measure the full-suite critical path.

The missing-authorization proposal check also runs in `test_autonomous_proposal_unit.py`, with an independent
empty temporary directory. It still checks that proposal bytes are not read and no run directory is created;
it no longer prepares a repository, approved plan, or proposal that the rejected call must not inspect.

Amendment command retry selection now runs in `test_autonomous_amendment_execution_unit.py` against synthetic
observations. It preserves the terminated, uncertain, exhausted, forged-intent and changed-protection cases,
and explicitly checks that source freshness is requested before retry. Real command execution, interrupted retry,
source-protection checks and preserved user files remain in `test_autonomous_amendment_probe.py`. One local
sequential run took 0.091 seconds before and 0.002 seconds after, excluding discovery; the unit test doubles
the actual source freshness and filesystem boundaries, so this is not an end-to-end comparison.

### Usage hook fixtures

The stop and interrupt tests in `test_ship_usage_store.py` replace the hook's module loader with real in-process
state and store modules, and only need the marker file used to locate the project. Their run directories,
usage records and locking behavior remain per-test and real. Other hook cases still exercise loading from a
copied installation. One local sequential run of these two cases took 0.216 seconds before removing the
unnecessary package copies and 0.011 seconds after, excluding discovery; this is not a full-suite measurement.

The model parser's canonical IDs and cached aliases are checked directly in `test_agent_models_unit.py` without
creating role and host directories. `test_initialize_profile_preserves_comments_and_other_sections` still checks
the parsed models, catalog and aliases through the real configuration file after updating a profile.

The non-Git capture scope check is in `test_state_filesystem_integration.py` with a fresh real directory;
it no longer initializes an unrelated Git repository. It still rejects an empty scope and captures the scoped
file. In one local sequential run it took 0.164 seconds before and 0.003 seconds after, excluding discovery.
The separate Git capture test also passed alongside it in a two-worker run.
The serialized-manifest tampering check uses a valid synthetic Git-shaped manifest and a real temporary file
in the same module; it verifies the original fingerprint before changing the file hash, without initializing
an unrelated repository. One local sequential execution took 0.161 seconds before and 0.003 seconds after,
excluding discovery. Both cases passed together in separate workers as well.
The pinned baseline symlink case also lives there: it still creates and reads real links under a read-exclusion
policy, but does not prepare Git state. One sequential execution took 0.172 seconds before and 0.016 seconds
after, excluding discovery; all three filesystem cases passed in separate concurrent workers.

### Gate-repair and pricing splits

Codex telemetry's in-memory baseline and token-stream decisions live in `test_codex_telemetry_unit.py`;
the rollout and session scenarios retain their real-file coverage in `test_codex_telemetry.py`.

The gate budget-output parser test moved unchanged from `test_autonomous_gate_repair.py` to
`test_autonomous_gate_repair_unit.py`; it no longer creates a lifecycle project. The remaining gate-repair tests
exercise real phase transitions, evidence and subprocess behavior. Their reusable setup and the two scenarios
called by other suites are in `autonomous_gate_repair_fixtures.py`; callers inherit the fixture rather than a
test class. Representative lifecycle and retry cases must pass after moving this fixture. A local one-case
measurement before the split was 0.022 seconds excluding discovery; this is not a full-suite benchmark.

Pricing arithmetic tests moved unchanged into `test_ship_pricing_unit.py`; the configuration-file override
case remains in `test_ship_pricing.py`. Both files are selected by `make test-fast`, preserving that command's
previous assertions. The Git slice inventory and scope reconciliation tests now own a fresh temporary directory
instead of inspecting the shared `/tmp/project` path. Their synthetic inventories still test the same decisions;
separate real Git cases remain responsible for filesystem and process boundaries.

The repair-policy type case moved from the autonomous repair lifecycle fixture to
`test_contract_policy_unit.py`, where `contract_rules.validate_contract_header` directly checks the same invalid
value and additionally accepts both Boolean values. `contract_validation.contract` calls that validator for all
policy flags. The implementation-policy case now also checks valid Boolean values directly, while
`test_contract_requires_explicit_complete_authorization` checks that wiring through the real serialized
contract. No tests claiming to verify source, evidence or worker state were removed.
The preflight-recovery budget, cross-repository checker policy and plan-gap policy cases likewise exercise
`validate_contract_header` directly, retaining their valid and invalid input combinations. The existing
`test_contract_requires_explicit_complete_authorization` continues to exercise authorization and policy
validation through serialized `workflow.contract` input.
The non-Git inventory policy's Boolean validation also runs directly in `test_contract_policy_unit.py`;
the setup suite retains real contract loading, required inventory creation, and history-tampering checks.

The Git baseline selection decision is isolated in `test_git_slice_baselines_unit.py`; real baseline publication,
source preservation and tamper detection remain in `test_git_slice_baselines.py`. The unit case owns an empty
temporary directory instead of depending on a shared `/tmp/project` directory.

Report rendering and argument validation now have their own `test_ship_report_unit.py` cases. Tests that read
transcripts, resolve run directories, or execute the CLI remain in `test_ship_report.py`. Both remain in the
fast selection, so existing report assertions continue to run during quick feedback.
Telemetry attribution and counter decisions without artifact access live in `test_telemetry_unit.py`; transcript,
OCX file and sealed-event checks remain integration cases. Per-agent accounting tests restore their temporary
`OCX_LOG` override after each case so it does not leak into later tests in the same process.

Pure decisions for related-run contract comparison, check-output sanitization, process-group permission errors,
prior lifecycle selection and cross-repository criterion ownership now run without their former lifecycle
fixtures. Their test bodies and assertions are unchanged. Real subprocess, source and history cases remain in
their original modules; the moved cases alone do not demonstrate a significant full-suite speedup.

The analyzer's frontend-command membership check now runs without the history fixture, and remains in the fast
selection. Historical convergence and stale-fingerprint tests still use real serialized files. Artifact evidence
construction and command substitution checks now use an in-memory contract in `test_ship_artifacts_unit.py`;
the end-to-end artifact tests retain real Git setup, subprocess execution, input binding, sealing and tampering.
One local sequential execution of the moved artifact case reported 0.093 seconds before and under 0.001 seconds
after, excluding discovery. This single-case result does not establish a full-suite speedup.

Four slice-capture cases now use the independent temporary filesystem in `test_slice_capture_integration.py`
instead of preparing a slice lifecycle. They retain real Git metadata, exclusion, reserved-history, and symlink
swap checks, with unchanged assertions. One local sequential run reported 0.106 seconds before and 0.049 seconds
after, excluding discovery; this is not a full-suite measurement. The serialized contract and lifecycle scenarios
remain in the original slice suites. Author-rotation validation runs at the contract header, including the
default, both supported values and invalid input; real rotation and contract loading remain in lifecycle cases.

Two capture-stabilization cases moved to `test_state_capture_unit.py`. They already replaced `capture_once`, so
their synthetic observations retain the same equality and retry assertions without creating a Git index and a
manifest. The real Git test `test_git_capture_returns_the_stabilized_source_after_a_write_between_scans` still
checks a live file change during capture. In local sequential runs, the two decision cases took 0.693 seconds
before and under 0.001 seconds after, excluding discovery; these are individual observations, not a suite benchmark.

Model configuration text validation now runs in `test_agent_models_unit.py`, while reading actual configuration
files, generating roles, and checking symlink protections remain in `test_agent_models.py`; both stay in the fast
selection. The consumer-preflight decision with mocked history and producer observations is isolated in
`test_autonomous_gates_unit.py`; the gate suite still exercises actual probe execution and repository locks.
Reserved failed-check phase routing is covered in `test_reserved_slice_phase_unit.py`. The slice attribution
integration suite exercises the original author's scoped repair, dependent rechecks, review and assessment,
including a dependent check that requires its own author's repair.
`test_slice_resume_real.py` exercises bound status and resume for a live or completed slice worker after stop and
for a completed worker after controller loss; `test_slice_resume_unit.py` covers task identity and uncertain evidence.
`test_operation_resume_real.py` verifies reobservation of a live repository pre-review check without a second dispatch.

The exclusive archive rename case is isolated in `test_archive_rename_integration.py`. It uses real directory
descriptors and files, retaining both no-overwrite and successful-rename assertions, without staging an entire
archive transaction. One local sequential run took 0.035 seconds before and 0.002 seconds after, excluding
discovery. Trusted-helper cases still use real valid paths: an invalid synthetic path could cause a rejection
before the specific permission rule under test is reached.

Fix-amendment criterion ID, mandatory flag, participant and assessment-owner decisions are tested in
`test_fix_amendment_unit.py` with a standalone contract value. Registration, historical approvals and sealed
evidence remain covered by the workflow and amendment integration scenarios.

State-publication tests use a fresh temporary directory without initializing an unrelated Git repository.
They retain actual concurrent writes, process exit, append-only conflicts and pinned-directory swap checks.
In one local sequential run, the five cases took 0.697 seconds before and 0.124 seconds after, excluding
discovery. They also passed in reverse order and in separate concurrent test processes.

Finding identity, recurrence and applied-result validation cases live in `test_ship_state_unit.py` and use
synthetic manifest data. Tests binding evidence to changed source, real manifests and logs remain in
`test_ship_state.py`. A local sequential run of the three moved cases took 0.410 seconds before and under
0.001 seconds after, excluding discovery; this does not measure the full suite.

Four reservation arbitration cases use mocked pending records and authorization in
`test_slice_repo_repair_reservation_unit.py`; real concurrency, exclusion, evidence, and budget checks remain in
the reservation integration module. One local sequential run of the four took 0.052 seconds before and 0.001
seconds after, excluding discovery. Synthetic grouping and sharding decisions are in `test_test_grouping_unit.py`;
the integration module retains CLI invocation, real discovery and custom `load_tests` checks.

The rule requiring every declared command claim to match its run is in `test_ship_artifacts_unit.py` beside
related evidence-construction decisions. Finding-proof CLI, serialized review binding and history checks remain
in `test_finding_evidence.py`; slice batch and multi-repo amendment scenarios retain their real artifact coverage.

Six Git inventory decision cases live in `test_git_inventory_decisions_integration.py`. They compare synthetic
manifests while retaining real temporary paths for filesystem spelling resolution, without creating a Git commit.
The original inventory suite retains Git metadata, ignored files, worktrees and capture races. One sequential
local run of the six took 0.551 seconds before and 0.006 seconds after, excluding discovery; reverse order also
passed. These measurements do not establish the duration of the complete suite.

Amendment-check proposal parsing and command validation are in `test_autonomous_amendment_probe_unit.py`;
real dispatch, retries and source protection remain in the probe integration suite. Supported handoff shape
validation is in `test_repo_handoffs_unit.py`, while producer observations and sealed input checks retain real
files in `test_repo_handoffs.py`. These separations do not themselves establish a full-suite speedup.

The slice implementation policy dependency check is a contract-header unit case, while the reserved-history
path check uses the lightweight real-filesystem slice-capture fixture. Slice author bindings, review, integration
and acceptance retain real recorded state and history. The previously separate path case retains its assertions.

Scheduler scenario helpers used by the Git author and handoff suites live on the shared fixture. Discovery
verification checks that calls to shared test and scenario helpers resolve on each discovered test class. A
fixture-only check reached all seven corrected Git wrappers; their real lifecycle executions were included in
the completed full-suite run reported above.

Supervisor guard-recovery tests use the lifecycle fixture with a minimal autonomous contract instead of copying
role files and running model synchronization. They still publish, reload and tamper with real recovery records.
One local sequential run took 0.298 seconds before and 0.056 seconds after, excluding discovery; all three
also passed in reverse order. This is not a complete-suite measurement.

Deadline binding through a run-directory symlink uses independently created contract, run and scheduler-binding
files without model synchronization. The real symlink and changed-run seal checks remain. One sequential local
run took 0.095 seconds before and 0.011 seconds after, excluding discovery.

Identical test bodies in Git, non-Git and Git-ignored recovery scenarios run under different setup and source
policies; do not delete one merely because its assertions or helper calls match. The ignored-file cases also
exercise preservation of user data that a normal untracked-file scenario does not establish.

## Migration procedure

1. Choose one behavior family and record the existing test IDs, cases, assertions, runtime and relevant source
   boundaries. Distinguish group timing from individual timing; use identical revision, test selection and
   comparable machine load for before/after measurement.
2. Create an assertion matrix: success, refusal, retry and exhaustion, source preservation, evidence/seal
   integrity, historical audit, and real process/lock behavior where applicable. Mark each existing assertion
   as retained end-to-end, verified by a real integration test, or covered by a new component test. An empty
   cell is not proof that the corresponding behavior is unnecessary.
3. Write the replacement at the responsible entry point with a minimal valid per-test state. Prove positive and
   negative behavior and check that critical failure conditions make the test fail. Keep tests independent:
   separate temporary directories, no ordering or shared mutable state, and restored patches. Run individually,
   in reverse order and concurrently.
4. Retain representative real-boundary cases, including adversarial changes to source and evidence. Confirm
   installed-path behavior and both platforms where relevant. Only then remove duplicated full-lifecycle setup.
5. Run focused tests and `make test-fast`, then the complete `make test`; compare complete before/after results
   and record skips. Run the relevant GitHub Actions shards before drawing conclusions about CI time. Do not
   change `make test` or CI coverage merely to produce a faster result.

## Execution and CI

The current `make test-fast` is a fixed subset of modules, not a comprehensive unit suite; `make test` still
runs the complete set. `suite_categories.py` records reviewed module classifications. `make test-unit` runs the
reviewed unit modules; `make test-integration` runs reviewed integration modules **and all unclassified tests**;
`make test-unclassified` shows cases that are not yet in the registry. At the discovery snapshot above there
were none; newly discovered cases default to unclassified and also run with integration. A category does not
mean that all optimization opportunities or individual assertions have been audited. Classify mixed modules
only after splitting and auditing their fixture boundaries.
The grouping tests verify that unit plus integration preserve the discovered multiset, including duplicates and
custom `load_tests`. GitHub Actions currently
uses 128 Ubuntu shards and macOS smoke jobs, with a separate full macOS schedule; local and CI wall times have
different bottlenecks. No estimate of a twofold full-suite or CI improvement is established by this map.
