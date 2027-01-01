# Dispatched sessions on Sovite, 1 January 2027

## Operator direction

> I'd like to keep main interactive sessions with me on the workstation, and on request, scheduled task, or otherwise have dispatched sessions take up work on the local inference cluster

> Proceed with Sovite for full implementation of the system. Dispatched sessions should include claude or codex in coordinating role, responsible for queue and merging to main by dispatched sessions. They can just call local inference model for implementation when I want them to.

> All requisite tooling should be made available for the agents, and a full testing setup / environment should be available for rapid iteration

## Coordinator's notes

Only the quotes above are the operator's words. This section and the ones below
are the coordinator's account of how to apply them.

A night run on another host stalled for seven hours when the workstation
shut down. Its route to the model went through the workstation. The coordinator
infers that dispatched work must keep running with the workstation off, and so
that the cluster needs its own model access next to the tooling and test
environment the operator asks for.

## Who may merge

A dispatched Claude or Codex coordinator is responsible for the queue and may
merge to `main` within its repository grant without a separate operator decision
for each merge, subject to the conditions below. Keep one integration owner per
repository at a time. Implementation workers have no landing rights. This record
gives interactive sessions nothing, and no session merges work only it reviewed.
The resource owner still checks current authority and the exact revision. The
record gives no authority to push directly to `main` and changes no other
protected operation or repository protection. A coordinator never writes a
`hand-pass@` title or otherwise satisfies an operator-only gate.

**Coordinator's reading, binding until the operator changes it.** Merge only
through a pull request, after the repository's required checks are green and a
second session with authority to reject has reviewed that revision in a fresh
context and accepted it. A new revision needs a new acceptance. Where other
guidance lets a session land work on fewer conditions, a dispatched coordinator
follows these.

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

## What does not change

Data-class and private-inference rules are unchanged; work a hosted coordinator
may not read is not dispatched to one.

## Existing text

Marked in place, with the old text readable:

- [Bounded execution environment](../architecture/bounded-execution-environment.md):
  the tier 3 merge approval. The implemented gate, the tier 2 destination
  restriction and approval for other tier 3 operations stand.
- [December execution alternatives](2026-12-26-execution-alternatives.md): the
  landing restriction, which still covers implementation workers, and "Drop
  general queue, runner management and console development".
- [Estate evolution plan](../plans/agentops/2026-10-17-estate-evolution-plan.md),
  26 December amendment: the same queue, runner and console clause.
- [Cluster operations plan](../plans/agentops/2026-12-24-cluster-operations-kaos.md#qualified-routing):
  local-model ranking, retry and fallback.
- [Maintenance lane](../runbooks/maintenance-lane.md): "human merge".

Unaffected:

- "Unapproved merges" in the [trusted-service boundary
  design](../plans/2026-09-26-trusted-service-boundary-design.md), and decisions
  2 and 7 of the [cloud enablement plan](../plans/2026-09-26-cloud-enablement-plan.md).
  They govern the effects service and hosted cloud sessions and Routines. A
  dispatched coordinator on Sovite gets no authority through them.
- [Shared dispatch mechanics](2026-10-25-shared-dispatch-mechanics.md): it
  already refuses a blanket operator-approval merge gate.
- The standing landing permission in the [workspace
  instructions](../../templates/workspace/AGENTS.agentops.md) and the
  [item-done skill](../../skills/item-done/SKILL.md) is neither widened nor
  narrowed for interactive sessions. A dispatched coordinator meets the
  conditions above, and a brief cannot give a dispatched implementation worker
  landing rights.
- The [dispatch review skill](../../skills/dispatch-review/SKILL.md) already
  forbids merging in the review context.
- The [split-horizon architecture](../architecture/2026-09-27-agentic-ecosystem-and-split-horizon.md)
  records that merges run from the workstation or devbox today. That describes
  current credential placement, which this record does not change.
- The maintenance lane still counts a merge or push by a local-tier worker as a
  critical failure.
- The [retired hybrid dispatch runbook](../runbooks/hybrid-dispatch.md), handoffs
  and closeouts are historical records.

## Delivery

The `model-routing.json` change delivered with this record is on a protected
path. The pull request needs the operator's `hand-pass@<full head sha>: ...`
title after the final push. No agent sets it.
