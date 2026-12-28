# Code principles

These principles guide changes to the source package, including lifecycle helpers, the analyzer, the installer,
host adapters, hooks, and the Run Explorer. They apply to new code and to code changed during a task. Choose
designs that make behavior easy to understand, verify, and maintain.

[`PROTOCOL.md`](../workflows/ship-fix/PROTOCOL.md) defines lifecycle behavior and evidence rules.
[`AGENTS.md`](../AGENTS.md) defines repository invariants. Apply the principles below within those contracts.

## Proportional design

- Start with the requested user outcome and the normal end-to-end path. Prefer the simplest design that satisfies
  the stated requirements and existing contracts, and reuse the mechanisms already present in the package.
- Add a layer, fallback, configuration option, or new dependency when it addresses a concrete requirement,
  observed failure, or supported operating condition. Explain its purpose where that is not clear from the code.
- Do not build speculative frameworks or elaborate recovery paths for hypothetical situations without evidence
  that they matter for this task. If such a case remains relevant, describe the limitation instead of expanding
  the implementation without a reason.
- Keep verification proportional too: cover the normal path and the interruption, concurrency, compatibility,
  and evidence cases required by the task or protocol. Add other cases when they reveal a distinct meaningful risk,
  rather than multiplying tests that repeat the implementation.
- Simplicity does not permit skipping an explicit requirement, weakening the evidence rules, resetting budgets,
  or presenting an unverified result as complete. When a real constraint makes a simple solution insufficient,
  address the constraint at the existing boundary and keep the tradeoff clear.

## SOLID

### Single responsibility

- Give each module, class, and function a coherent purpose. Group code by the behavior and rules that change
  together, such as evidence validation, transition decisions, or persistence.
- Separate decision making from filesystem access, subprocess execution, presentation, and host-specific
  integration. Keep orchestration responsible for coordinating these operations and their ordering.
- Split long or branch-heavy functions at meaningful steps when doing so makes inputs, outputs, and invariants
  easier to follow. Use file and function length as a signal for review.

### Open for extension

- Add behavior through existing domain boundaries and established extension points when they fit the change.
  Keep shared rules in one place so adding a host, evidence kind, or lifecycle operation does not require
  duplicating those rules.
- Introduce an abstraction when it represents a real variation or removes meaningful duplication. Keep a direct
  implementation when the behavior has one clear form.

### Substitution

- Implementations behind the same interface must honor its input, output, error, and side-effect contracts.
  An adapter, replacement, or test double must preserve the guarantees callers depend on.
- Preserve supported CLI entry points, artifact formats, and historical run behavior when making compatible
  changes. Document and migrate an intentionally incompatible change.

### Interface segregation

- Give a consumer only the operations and data it needs. Keep interfaces and injected dependencies focused on
  a cohesive use case. Split broad dependency bundles along real responsibility boundaries.
- Keep command-line parsing, domain operations, artifact access, and host-specific adapters separately usable.
  Preserve the established standalone helper invocation and installed-path behavior.

### Dependency inversion

- Keep lifecycle and evidence decisions independent of a particular host or filesystem implementation.
  Supply the required operations through explicit, narrow interfaces at the boundary.
- Resolve dependencies in the composition layer. Keep path discovery, I/O, and host-specific details close to
  their adapters. Use plain functions and standard-library types where they express the boundary clearly.

## Domain-driven design

- Use the lifecycle vocabulary consistently in code, tests, and documentation. A contract, transition, evidence
  record, review, gate, budget, and completion certificate have distinct meanings and responsibilities.
- Organize code around cohesive domain capabilities. Keep repository and slice lifecycle rules identifiable,
  and make their shared evidence, history, and budget dependencies explicit.
- Keep domain invariants close to the operations that enforce them. Validate inputs and required evidence before
  publishing a transition or certificate. Preserve the authoritative rules and terminology in `PROTOCOL.md`.
- Model concepts, identities, and state changes explicitly when doing so prevents invalid combinations. Introduce
  entities, value objects, services, or aggregates only when they clarify a real invariant or boundary.
- Keep infrastructure details at the edges. Domain logic receives the observations it needs and communicates
  decisions through clear inputs and outputs. The responsible boundary performs filesystem and host operations.
- Preserve historical semantics. Auditing a recorded event uses its sealed evidence and inherited read policy.
  A current transition verifies the current source and its dependencies before publication.

## Clean code

- Name functions, variables, and modules for their domain meaning and observable behavior. Keep names consistent
  with the protocol and existing callers.
- Prefer straightforward control flow, explicit data, and small cohesive operations. Extract a helper when it
  makes a concept or repeated rule clearer. Avoid indirection that only moves complexity elsewhere.
- Keep dependency lists and function parameters understandable. Pass related values together when they form a
  meaningful domain concept and keep unrelated capabilities out of the interface.
- Represent invalid input, unavailable observations, blocked operations, and failed checks explicitly. Preserve
  the underlying failure and useful context for callers and diagnostics.
- Keep side effects visible. Validate before publication, use the established locking and write-once mechanisms,
  and account for interruption, retries, concurrent operations, and partially published artifacts.
- Apply inherited read exclusions before accessing paths. Use the existing guarded and descriptor-pinned access
  mechanisms where required. Preserve immutable history, seals, and the distinction between evidence and judgment.
- Remove dead code and unnecessary duplication when the change makes their behavior and callers clear. Keep
  comments focused on invariants, constraints, or decisions that the code alone cannot convey.
- Keep the package portable, project-agnostic, compatible with Python 3.11 and later, and dependent only on the
  standard library at runtime.

## Boy Scout principle

- Leave the code touched by a task clearer and easier to maintain. Fix relevant nearby issues as part of the
  change when they fit the approved scope and can be verified without compromising the intended behavior.
- Keep improvements focused and preserve existing contracts. Record an issue or report a finding when its
  resolution requires a separate scope or a decision that is not available during the task.

## Verification and change review

- Cover all functionality with automated tests. Exercise each supported behavior through an appropriate entry
  point and verify its observable outcomes and invariants. Add or update tests as functionality changes.
- Trace each change through its normal entry points and existing callers. Check compatibility with previously
  created contracts, artifacts, and run histories when the affected code reads or writes them.
- Test the behavior affected by the change, including relevant rejection paths, stale or missing evidence,
  interruption, retry, concurrency, and read exclusions. Use real temporary run artifacts for lifecycle scenarios.
- Keep tests deterministic and independent of network access and a model gateway. Use existing fixtures where
  they preserve the relevant behavior, and assert outcomes and invariants. Use coverage measurements to find
  untested paths and examine the quality of assertions.
- Update the protocol, affected skills and roles, documentation, and release notes when their contracts or
  user-visible behavior change. Follow the repository's documentation rules and run `make test` before completion.
- Review changes for clear responsibility boundaries, explicit dependencies, failure handling, compatibility,
  evidence integrity, and test coverage. Address a real problem at the appropriate boundary.
