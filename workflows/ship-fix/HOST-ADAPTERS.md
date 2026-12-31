# Host capability adapters

The shared `ship` and `fix` skills start the autonomous controller for new work. This page maps host
capabilities for controller dispatch and for continuing supported historical interactive runs. The lifecycle,
evidence requirements, budgets and artifact formats are identical on every host.

## Common operations

The autonomous controller dispatches through the configured noninteractive host executable and applies the
contract's recorded limits. Its entry point does not require the interactive session capability check or ask for
routine decisions. The following mappings apply when continuing a historical interactive lifecycle or handling
an explicitly requested operation that is not supported by the controller; they do not authorize bypassing
evidence or inventing a user decision.

Map these operations to the host's own capabilities:

| Workflow operation | Required behavior |
| --- | --- |
| Inspect and edit files | Use the host's workspace file tools, with the paths and write scopes supplied by the workflow. |
| Run a helper or declared check | Use the host's shell from the project root. Invoke each workflow helper as one standalone command exactly as specified by `PROTOCOL.md`. Record phase telemetry with the `ship_state.py phase` flag form and let `at`/`session_id` auto-fill; do not build phase JSON with file edits or query the clock. Pass the staged deliverable manifest to pre-review checks. Use `ship_run_checks.py gates` for final gates and `ship_state.py digest` for read-only status and version bindings. |
| Read or validate in parallel | Run independent reads and read-only validations together in one host exec cell; one cell is one request. Keep edits and other mutations as separate invocations. |
| Batch per-repo operations | When one operation is independent across repos, run it once for all of them: `ship_state.py digest --all-repos`, `ship_state.py record-evidence --batch FILE`, or `ship_run_checks.py gates --all-repos` / `--repos a,b`. A per-repo loop (one repo per cell) is forbidden; use the batch flag or one cell with `Promise.all`. |
| Check a repair budget | Before repo review-fix preparation run `ship_state.py review-fix-next`; for other repairs run `ship_state.py review-budget` before telemetry or author dispatch. For gate-fix use `gate_fix_budget.remaining_attempts` and stop gate repair if zero. For exhausted review-fix or plan-gap, present the usage and relevant findings or criteria, then follow the user decision rules in the protocol. |
| Defer a Suggestion | Show the finding and linked criteria, obtain the user's explicit decision and reason through the host's user-input capability, and record the decision using the protocol's deferral transition. |
| Add requirements to a started multi-repository fix | Present the exact criteria and participating repositories, record the user's explicit decision, then invoke `ship_state.py amend-requirements` as specified in the protocol. Pass the amendments and new evidence to an independent plan-checker. |
| Replace a setup-only run | Prepare the new contract draft and follow the protocol's `replace-setup` procedure. `--check` can inspect blockers before publication. Carry actual predecessor budgets and validate the published run. |
| Recover missing legacy source captures | Use the protocol's signed host observations and independent allowed-signers file. The recorder must cover the original dispatch, actual writer, file versions, result and continuation. Do not infer missing observations from the final diff. |
| Recover already accepted slice repairs | Follow the protocol procedure with `ship_state.py slice-gate` and `ship_state.py transition`. At exhaustion, collect explicit approval for a recovery-bound grant or stop at the current repo state. Continue with independent pre-review checks and fresh repo review. |
| Continue a partial repo review fix | Use `review-fix-next` with the interrupted and retry phase IDs, save its recovery object, and bind it to the retry phase-start. For a failed reserved retry use `--failed-retry-phase-id` and a fresh retry ID. Follow the protocol's partial repo recovery procedure, preserve the observed author and capsule handoff, and obtain new phase-bound finding evidence. |
| Dispatch an agent | Select the matching role (`implementer`, `reviewer`, `plan-checker`, `slicer`); pass the full task handoff and record the actual agent ID and tool/session correlation IDs. Start every fresh subagent with only its explicitly passed package and no inherited parent-session history. Use the role's plan, contract or draft path, protocol and run paths, and required capsule/findings/manifests. Before a run exists, the plan-checker proposal mode instead receives the caller-owned input context and cannot certify a contract. If the host cannot spawn with fresh context, record the phase blocked or handed off under the general adapter rule. |
| Propose slices before contract publication | Use `slicer-proposal` for both boundaries in the protocol's “Slice schedule” procedure. After a successful start, spawn a fresh read-only `slicer` with CONTRACT_DRAFT_PATH, the exact approved PLAN_PATH snapshot, repo identity, run/protocol paths and read exclusions. Collect its attributable final result and close the attempt with the real agent and correlation IDs. If dispatch or collection fails, record the observed status and end reason. Select the schedule under the contract's autonomy authorization, or collect the user's explicit decision, then use `seal-slicer-contract` followed by `validate-run`. |
| Autonomous slicer bootstrap | When the proposal requests slicing, the detached bootstrap journals a read-only slicer before run publication, verifies its role and input under repository locks, validates a sequential schedule and binds the observed proposal and authorization into the contract. Re-entry reuses recorded operations and eligible technical retries; it does not fabricate a user decision or relax later evidence. |
| Recover an unexpected controller or bootstrap error | Re-enter the recorded step within its bounded technical retry budget, retaining the original state, input, authorization and diagnostic chain. The detached supervisor can restart after an unexpected controller exit when its recorded operations permit it; an unresolved attribution requires reconciliation. Inspect status and do not start a competing controller while its lock is held. Rejoin any live operation; do not classify an explicitly reported blocker as a technical failure. The active host agent diagnoses stopped runs under the protocol and may resume after an authorized correction when the diagnosed action permits it; ordinary checks remain required. |
| Continue an unsliced Git author | Rejoin the recorded attempt and verify its sealed worktree observation and baseline. Preserve Git-invisible protected work before dispatch, and reconcile only changes attributed to that attempt. Bind repair source at both phase boundaries, recheck the retry chain under the original budgets and require the ordinary independent review and assessment. |
| Recover a supported repo review across accepted slices | Retain the reserved repo pass and original authorization, resume each identified original slice author, and rejoin its recorded operation. Require source-bound finding evidence, fresh checks and independent slice reviews; recheck dependent slices and record the ordinary repo recovery before the whole-repo review. For eligible Git or non-Git unregistered edits from a failed or completed attempt, bind the scope report and initial source proof to the original attempt and ask the same author to inspect and adopt only recognized files. Count a completed handoff requiring reconciliation against the scope retry budget. If a fresh slice review requires another fix, resume its author and use the verification-only follow-up task to refresh that owner's repo evidence. For multiple authors, the last author separately verifies all original findings on the combined source and repeats that verification after its own later slice repair. |
| Continue an agent | Resume or steer the original author when the workflow requests it. A delivery acknowledgement is not completion. Record an actual result before recording phase-end. |
| Wait for an agent result | Use a blocking dispatch when it returns the identified result. Otherwise use a host notification when it guarantees resumption and identifies the sender; otherwise use a blocking wait with the longest timeout allowed by the current session. Pass all active targets when supported. After a timeout leave the phase open and repeat the blocking wait without a separate status check. Interrupt an agent or set end_reason only on actual grounds. A delivery acknowledgement is not completion; retain results for other agents and wait for the concrete phase result. |
| Bind an observed agent operation | When an operation was recorded under the run's `operations/` directory, pass its task path to the phase-end helper with `--agent-operation-path`. The helper validates the actual identified response and seals its supporting records. |
| Collect a runtime-driven read-only review | Supply `RESULT_MODE=return` and the current source manifest in the reviewer task. Materialize its returned review and static observations through the runtime before the ordinary review transition. |
| Ask the user | Use the host's interactive user-input mechanism when a workflow requires a decision or explicit approval. Never infer approval from silence. |

For a fresh autonomous CLI reviewer dispatch, the internal scheduler checks managed role adapters for the chosen
host. On adapter drift it runs `agent_models.py sync` for that host, checks again, and launches a fresh CLI
session; model assignments remain in the project configuration. Invalid configuration, excluded files,
symlinked targets or failed synchronization stop the dispatch with the observed error. Existing interactive
host sessions still follow the reload requirement below.
For a journaled implementer, the noninteractive host receives only the phase's assigned repository as an
additional writable directory. Autonomous whole-repository implementation binds the current ready state and
rechecks that source after acquiring the repository lock before starting the process.
The supported initial author returns a JSON handoff with `status`, `matrix` and capsule draft paths; the
controller runs scope checking, seals a named capsule using the observed session identity, and records the
operation-bound implementation transition. A blocked or incomplete author is preserved for recovery rather
than silently restarted.
The supported whole-repository review repair returns `status`, `applied` and capsule draft paths, plus an
optional matrix path. The controller checks the review-fix budget first and binds the actual host session,
the recorded finding evidence and the capsule to the repair transition.
For supported shared criteria, the independent checker receives the bound producer observations and effective
read exclusions. Its journaled operation holds shared locks for all participating repositories, rechecks them
before dispatch, and records the source bindings at both phase boundaries.

A new main (orchestrator) session is opened by the user; the workflow cannot start one with a tool. If the
host has no rotation mechanism, the run continues in the current session — this is a limitation, not a
blocker. On resume, the user confirms that the previous main session is closed.

If a host lacks a required operation, stop that phase and report it as blocked or handed off. Do not skip
independent review, user decisions, telemetry or evidence to make the run appear complete.

## Claude Code

- For `usage-session`, use `--host claude` and pass `--session-id` only when the actual main session ID is available.
- The `PreToolUse` and `PostToolUse` usage hooks read the protocol marker from the agent prompt and record the host's `tool_use_id`, `session_id` and returned `agentId` when provided. `SubagentStop` can correlate a pending call through the agent metadata's `toolUseId`.
- `SubagentStop` captures a matching identified open agent phase. A hard interruption can occur before the host reports the dispatch identity or flushes its transcript, leaving a bounded partial observation.

- Custom agent role names map to `.claude/agents/<role>.md`.
- Generated `model` frontmatter uses `inherit` by default, or the Claude alias cached by `ocx_models.py` for a pinned role assignment
  in `.agents/agent-models.yaml`, including `[1m]` when OCX advertises it.
- Dispatch roles with Claude Code's agent tool; continue a running author with its messaging tool; collect
  required decisions through the user-question tool.
- Every agent dispatch starts the native agent with fresh context; do not forward any parent-session history. Omit the Agent tool isolation field so workflow roles share the current working directory.
- Native agent dispatch is blocking and returns the agent's result, so do not add polling around it. When continuing a running author through the messaging tool, wait once for that resumed task's actual result; a delivery acknowledgement is not completion.
- Run helpers from the project root at `.agents/workflows/ship-fix/scripts/<script>.py`.
- The trusted-command hook loads through `.claude/settings.json` and resolves to the shared
  implementation under `.agents/workflows/ship-fix/hooks/`.

- New main session: an ordinary new Claude Code chat/session; there is no dedicated rotation command. The
  old session is closed by the user (no programmatic check).

## Codex

- For `usage-session`, use `--host codex`; the helper reads `CODEX_SESSION_ID` or `CODEX_THREAD_ID` when available.
- The `PreToolUse` and `PostToolUse` usage hooks read the protocol marker from the agent message and record the host's call, session and returned agent or task identifier when provided.
- `SubagentStop` captures matching open phases. `Interrupt` also records a boundary for an active orchestrator session. Codex limits the interrupt hook runtime, so an interrupted capture can leave the last published measurement as the newest one. Rollout cache-write counters or model contexts can be absent.

- Custom agent role names map to `.codex/agents/<role>.toml`.
- Generated role files omit the `model` field for `inherit`; pinned assignments use the canonical ID in that field.
  The Codex session's configured provider routes the selected model.
- Use Codex's custom subagent dispatch and follow-up controls for role dispatch and continuation. Preserve
  the returned agent ID and session/tool correlation IDs in run telemetry.
### Session capability check

Before creating or replacing a run, freezing a contract, or dispatching any agent, the orchestrator inspects
the available tool schemas and descriptions in its own session. Repeat on resume before continuing. This is
an inspection, not an agent dispatch. `agent_models.py check` validates generated files and model assignments;
it cannot see session tools or establish these capabilities. Check each of the following against the current
session, including permissions and any explicit host restrictions:

1. **Named role selection.** The dispatch tool must select each installed role required for the work and load
   its configured role behavior and model. `spawn_agent` with `agent_type` is one such interface. A documented
   equivalent is acceptable. `task_name`, a model override, or copying role instructions into a generic agent
   does not establish that guarantee. Check implementer and reviewer, plan-checker for ship or a complex fix,
   and slicer when slicing may be needed. Check the remaining roles on resume.
2. **Fresh context.** The dispatch interface must guarantee a new agent without parent-session history.
   Use explicit `fork_turns: "none"` when supported. A different interface is acceptable only when its
   description guarantees the same behavior. Omitting `fork_turns` does not establish this guarantee.
3. **Identified result.** Dispatch must provide an actual agent ID, and the host must deliver that agent's
   final result. A targeted wait, a blocking dispatch returning the identified result, or an untargeted wait
   followed by a final message identifying its sender are acceptable. Status updates and delivery
   acknowledgements are not results. Preserve results from other agents and associate each with its ID.
4. **Author continuation.** When the chosen contract uses resume rotation, verify that the original author
   can be continued by ID and that the resulting task's actual result can be collected by ID.

If any required capability is absent or cannot be established, stop before run creation or contract freezing.
Name the missing capability and affected phase, explain the consequence, and give an actionable next step,
such as opening a session with custom role selection or updating the host configuration. Report unknown as
unverified, never as supported. Do not launch a paid agent to probe the interface. If an operation later
fails despite inspection, stop at that phase and report the exact error.

For example, if files pass `agent_models.py check` but the schema lacks a role selector, report:
"Cannot start: named role selection is unavailable. Independent review requires the configured reviewer role.
Open the project in a Codex session that supports selecting custom roles from `.codex/agents/`, then retry."

Use these independent synthetic examples when interpreting a session description:

| Dispatch and result interface | Decision |
| --- | --- |
| `agent_type`, `fork_turns: none`, returned ID, `wait_agent(targets)` delivers final result | Proceed using targeted wait. |
| `agent_type`, `fork_turns: none`, returned ID, untargeted `wait_agent` and final message with sender ID | Proceed using the identified final message. |
| `fork_turns: none`, returned ID and identified result, but no named role selector | Stop: named role selection is unavailable. |
| Named role selector and identified result, but fresh context is not guaranteed | Stop: fresh context is unverified. |
| Named role selector and fresh context, but only status or acknowledgement is available | Stop: identified result is unavailable. |

### Dispatch and waiting

- Pass the selected role using the confirmed role selector and use the confirmed fresh-context mechanism.
- `fork_turns: "all"` is forbidden for ship/fix roles.
- A followup_task/resume of an existing author is not a new spawn; repairs use capsule rotation as before.
- If a host version rejects `"none"`, record blocked with the exact error; do not substitute the behavior.
- When `wait_agent` accepts `targets`, pass all active IDs. When it has no target parameter, wait for an
  update and collect the separately delivered final message whose sender identifies the agent. An update from
  another agent does not complete the expected phase. After handling that update, wait again if the expected
  result has not arrived; this is event-driven waiting, not a timeout polling loop. Match the sender against
  the recorded dispatch ID and retain unrelated results for their own phases. Use the maximum `timeout_ms` permitted
  by the current session and host schema. Follow the
  common timeout and polling rules above; never interrupt on timeout alone.
- Run helpers from the project root at `.agents/workflows/ship-fix/scripts/<script>.py`.
- The trusted-command hook is configured in `.codex/hooks.json`; its small host adapter calls the same
  policy implementation as Claude Code.
- Record the actual host session id in every phase-start/phase-end: read `CODEX_SESSION_ID`, falling back
  to `CODEX_THREAD_ID`. When neither is set or the value fails `[A-Za-z0-9_-]+`, write an empty string;
  never guess.
- The `phase` helper auto-fills `session_id` from those environment variables (an explicit non-empty
  request `session_id` is preserved); a phase-end must match its phase-start's `session_id`.
- The project root may be a Git repository or a workspace. Do not rely on discovering its root with `git rev-parse`;
  the active project root is the directory containing `.agents/workflows/ship-fix/`.

- New main session: an ordinary new Codex session/chat; there is no dedicated rotation command. The old
  session is closed by the user (no programmatic check).

Keep model selection, permission settings, hook registration and native agent-file syntax in platform
configuration. Keep role behavior and workflow requirements in the shared sources.
