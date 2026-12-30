---
name: fix
description: Fix a bug or small improvement from a brief, with early environment checks, independent review and proof of the original scenario; no approved plan needed.
---

Run new `fix` work through the detached autonomous controller. Use the bug or improvement described by the user. If the request is missing, ask for it and stop. There is no plan path for this workflow.

Honor every explicit constraint and flag. If the controller cannot represent one, retain the input and follow the blocker diagnosis procedure; do not silently drop it or run a weaker scope.
Autonomous empirical prerequisites must be executed and static prerequisites independently inspected before
implementation; preserve any unavailable or unverified prerequisite as a blocker.
A standalone `scenario-observe` result is diagnostic only. The controller seals the complete initial selection
during preflight, reruns the same probe after gates and requires the independent checker to use its evidence.

Read `.agents/workflows/ship-fix/PROTOCOL.md` and `.agents/workflows/ship-fix/HOST-ADAPTERS.md` for the canonical lifecycle, host mapping, evidence, budgets and recovery. Preserve the user's approved scope, existing work, read exclusions and inherited policy. Do not invent evidence or report completion without the independently checked certificate.

Every workflow helper is one direct invocation from the project root:
`python3 -I -B .agents/workflows/ship-fix/scripts/<script>.py ...`
Do not combine a helper with `cd`, assignments, command substitution, heredoc, pipeline, redirection or unrelated shell commands. Use the host's file-writing capability when an input file is required.

1. Identify the target repositories from the request and project, or use explicit `--repos`. Preserve the exact original request. Prepare the JSON repository array of `{"id":"NAME","path":"/absolute/path"}` and the JSON read policy `{"read_excludes":{},"inherited_read_policy":null}` when no exclusions or inherited policy apply, carrying forward any actual inherited exclusions instead of replacing them with null. Resolve the host (`codex` or `claude`) and its absolute executable path using HOST-ADAPTERS.md. Use the user's request to execute this workflow as the autonomy authorization; do not ask for a second approval for the same work. Record the actual current time with timezone when accepting the user's instruction; do not fabricate an earlier approval time.
2. Select a unique absolute `RUN_DIR` immediately under `plans/.fix-runs/`. Invoke the following helper as a standalone command, substituting safely quoted literal arguments and preserving the exact request and authorization:
   `python3 -I -B .agents/workflows/ship-fix/scripts/ship_run.py auto --workflow fix --run-dir RUN_DIR --request REQUEST --authorization AUTHORIZATION --approved-at APPROVED_AT --repositories REPOSITORIES_JSON --read-policy READ_POLICY_JSON --host HOST --executable EXECUTABLE`
   The bootstrap plans, validates, initializes or rejoins matching history, and starts or rejoins the controller without resetting its budget. Do not create a replacement run to evade a blocker.
3. While bootstrap or the controller is running, observe it with `ship_run.py auto-status --bootstrap-dir BOOTSTRAP_DIR --repositories REPOSITORIES_JSON --read-policy READ_POLICY_JSON` or `ship_run.py status --contract CONTRACT_PATH`, each using the standalone invocation rule above. Rejoin an interrupted bootstrap by repeating the identical `auto` request; resume an existing stopped controller with `ship_run.py resume --contract CONTRACT_PATH` only when the diagnosed action permits it. If status confirms the saved controller has not been started and reports no unresolved bootstrap blocker, use `ship_run.py start --contract CONTRACT_PATH --host HOST --executable EXECUTABLE`. Apply the direct-command and bootstrap-helper read-policy limitations in `PROTOCOL.md` before invoking them. A bootstrap target receipt identifies the run but does not prove that its controller started or completed. Wait between observations instead of busy polling. Continue until a validated completion or a genuine unresolved blocker; never equate a running process, a green count, or a skipped check with completion.
   If you independently retained the selected contract path and hash, supply both `--target-contract CONTRACT_PATH` and `--target-sha256 CONTRACT_SHA256` to `auto-status`. Keep the original policy and apply the protocol's helper-loading limits; the target fields do not authorize a resume.
   Retain `controller_config_sha256` from the original start or verified bootstrap start response. Supply it to `auto-status` with the original target fields, or use bound `status`, `resume`, `recover` and `recover-preflight` with the original `--contract-sha256`, `--controller-config-sha256`, `--repositories` and `--read-policy`. After a recorded preflight, unavailable pre-review/gates dependency, or retired initial-author or reviewer executable correction, use bound `resume` with those same inputs. Bound `resume` can also reobserve recorded slice implementation, review, repair and checks, repository preflight, pre-review, gates, assessment, review repair, static checks and scenario observations, a stopped or interrupted initial whole-repository author or reviewer and, when diagnosis permits, an orderly stopped integrated-slice attribution observation without read exclusions. A recorded correction authorizes an independent recheck, not a pass. Guard the entry point before invoking Python and never infer the retained hashes from a later mutable configuration.
4. If the bootstrap or controller stops with a blocker, follow the autonomous blocker diagnosis and recovery procedure in `PROTOCOL.md` before reporting it. Resume the same run after an authorized, concrete correction; do not ask the user to resolve ordinary implementation or environment decisions. Report the verified result or a genuine unresolved blocker with its evidence and remaining work.

   For a reported initial-author or repository-reviewer host-executable blocker, use the protocol's `recover` command only after correcting the observed condition; rejoin pending work and retain the original run and budgets.

Use the status response's `diagnosis` to find the last observed stage, operation, available evidence, budget and next action. Inspect the referenced evidence before applying a correction.
When the recorded deadline is expired or invalid, inspect the evidence rather than requesting new work; continue observing any live operation.
For a declared unavailable check dependency, use the protocol's `recover` command with the reported blocker after making the concrete correction; rejoin its observation and resume only after it is recorded.
The direct command cannot yet recover controller-bound observations; follow the protocol's read-policy limitations.
If the failed repository check has no confirmed operation result, inspect and reconcile it before recovery or retry.
For an integrated-slice check failure, inspect the independent `attribution_path` and its routing. The controller
rejoins the recorded reservation and assigns a confirmed scoped repair to the original author; preserve a block
when settlement or attribution is unavailable.
If an integrated-slice attribution was stopped, use bound resume only when diagnosis permits it and the original policy has no read exclusions; otherwise preserve its operation for reconciliation.

When `auto` identifies a matching historical run that cannot use the controller, continue that same history using the reference; do not create a replacement. For `--resume-run RUN_DIR`, inspect its contract and history first. A run with a compatible autonomous controller keeps its original contract and budgets and follows step 3. For an existing historical run that cannot use that controller, follow [the historical lifecycle](references/legacy.md) solely to continue its existing history. For an explicitly requested `--from-review` operation requiring historical author-handoff recovery, follow that same reference; do not create an interactive legacy run for an ordinary new request.
