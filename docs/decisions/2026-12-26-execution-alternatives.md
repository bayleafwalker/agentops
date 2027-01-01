# Execution alternatives, December 2026

**Decision, 26 December.** Keep the current division of responsibilities
across the Vuoro tool family. Close the alternatives review. No provider
selection, migration or trials are scheduled. This is a documentation review.
It establishes neither operational equivalence nor savings.

## What warrants continued investment

Sprintctl owns work identity, acceptance criteria, settlement and dependency
release. Keep the decision, artifact revision, checks and attempt lineage
available after every pod, provider record and run log disappears. Use
ExperimentRecord to relate model and harness choices to accepted outcomes,
later corrections and operator effort. A completed run alone says little
about which model should get the next task.

- **Work.** Only the current attempt may advance the work.
- **Evidence.** Retain late submissions with their provenance. They cannot
  overwrite the accepted result or release dependent work.
- **Effects.** The resource owner checks current authority and the exact
  approved artifact at publication. Keep direct landing rights away from
  workers. Losing a task claim alone cannot invalidate an independent Git grant.
  **Superseded in part on [1 January 2027](2027-01-01-dispatched-sessions.md).**
  A dispatched coordinator may merge a pull request, with required checks green
  and accepted by a second fresh-context session, without a separate operator
  decision for that merge (the checks and review are the coordinator's reading).
  The restriction still covers implementation workers.

Lanectl routes work and reserves capacity against provider allowance windows.
Record expiry and reset times even when incremental spend is zero. Each lane
declares whether exhaustion or a change in subscription eligibility means
waiting, selecting another permitted provider or using explicitly authorized
API billing. Treat concurrent login renewal as an unresolved capacity constraint.

Sovite owns admission, the execution contract and the private/public inference
boundary. If approved private capacity is unavailable, classified work waits
or fails visibly. Routing and billing choices must respect that boundary.
Target Kubernetes pods behind a thin adapter. Drop general queue, runner
management and console development from the roadmap. Maintain existing
dependencies until their callers have a safe path off them.
**Narrowed on [1 January 2027](2027-01-01-dispatched-sessions.md) (coordinator's
reading).** Sovite work that dispatched sessions need, including coordinator
jobs, their queue handling and test environment, is not dropped. General-purpose
queue, runner management and console development stays off the roadmap.

## What the alternatives change

[Kelos](https://github.com/kelos-dev/kelos/blob/main/docs/reference.md)
documents pod placement and native Claude Code and Codex authentication.
Its refresh mechanism conflicts with externally reconciled Codex secrets.
Read it alongside ordinary Jobs when pod design begins. Keep credential
ownership explicit. [Trigger.dev](https://trigger.dev/docs/self-hosting/overview)
covers generic orchestration and run inspection, with process checkpoints
restricted to its cloud offering. Neither observation warrants a platform move.

[Paperclip's claim API](https://docs.paperclip.ing/reference/api/headless-board/)
checks tokens and epochs on completion. That overlaps work fencing. The
claim check alone establishes neither durable evidence nor control over Git.
[Agent Orchestrator](https://github.com/OrchestratorInc/agent-orchestrator)
and [Vibe Kanban](https://vibekanban.com/docs) illustrate supervised coding
workspaces. A richer console is secondary to acceptance and protected landing.

Freeze ActionQ feature work as a reference provider. Cap any cockpit at a
read-only projection. Cancel the phase-one td, Beads and Graphiti comparison
backlog. Shelve the open hosted Vuoro release. Preserve the full system
design while building only capabilities the existing providers cannot
reliably supply.

## Reopening conditions

Revisit the relevant decision when pod design begins, a provider offers
cross-provider subscription-window budgeting, or execution maintenance
displaces substantive work. None of these conditions automatically starts
a trial.
