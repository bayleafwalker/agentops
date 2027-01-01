# Dispatched sessions on Sovite, 1 January 2027

## Operator direction

> I'd like to keep main interactive sessions with me on the workstation, and on request, scheduled task, or otherwise have dispatched sessions take up work on the local inference cluster

> Proceed with Sovite for full implementation of the system. Dispatched sessions should include claude or codex in coordinating role, responsible for queue and merging to main by dispatched sessions. They can just call local inference model for implementation when I want them to.

> All requisite tooling should be made available for the agents, and a full testing setup / environment should be available for rapid iteration

A night run on another host stalled for seven hours when the workstation
shut down. Its route to the model went through the workstation. Dispatched
work must keep running with the workstation off. Provide the cluster with
its own model access, development tools and full test environment.

## Who may merge

A dispatched Claude or Codex coordinator owns the queue and may merge to
`main` within its repository grant without a separate operator decision
for each merge. Keep one integration owner per repository at a time.
Implementation workers have no landing rights. The resource owner still
checks current authority and the exact revision. Direct pushes to `main`,
other protected operations and repository protections are unchanged.

**Coordinator's reading, awaiting operator confirmation.** Merge through
a pull request only after the repository's required checks pass and a
second session reviews the proposed revision in a fresh context and
accepts it. That reviewer has authority to reject it.

This supersedes the per-merge decision in the [bounded execution
environment](../architecture/bounded-execution-environment.md) and narrows
the [worker landing restriction](2026-12-26-execution-alternatives.md).
Existing enforcement stays in force until the corresponding grant and
checks are implemented. Never bypass a refusal.

## Placement and admission

Use Sovite for requested, scheduled and triggered sessions on the local
inference cluster. Call a local model for implementation only when the
request explicitly asks for it. Never select it as an automatic fallback,
even if it qualifies under the [cluster routing plan](../plans/agentops/2026-12-24-cluster-operations-kaos.md#qualified-routing).

Qualify the environment on synthetic repositories before admitting any
real repository. Admit real repositories one at a time. Verify isolation,
independent access to tools and tests, recovery after the launcher stops,
and enforcement of the review and publication rules before real use.

On 1 January Sovite gained `ops submit`, `wait` and `result` for remote
jobs. The development profiles `coordinator-claude` and `coordinator-codex`
work only on synthetic repositories and export a candidate bundle.
They cannot publish or merge. [AgentOps dispatch](../dispatch/model-routing.md#dispatched-sessions-on-sovite)
can submit and collect these jobs. A completed job alone establishes
neither acceptance nor qualification.
