# Outcome routing: active dogfood practice

Operator instruction, 2026-11-04. Apply during real work; assess functionality and
fix or retire ineffective patterns. No preliminary policy PR, detailed coordinator
plan or separate benchmark project is required to start using this practice.

- Complete obvious minor tasks directly when delegation would cost more.
- Delegate useful outcomes with acceptance criteria. Select Luna or Terra by
  semantic complexity and uncertainty, not task granularity, file count or size.
- Give workers the outcome, acceptance criteria, constraints, ownership boundaries
  and escalation conditions. Workers own discovery, planning, decomposition,
  implementation, verification and repair within their authorized scope.
- Workers may use authorized native cheaper sessions, including OpenCode Go, for
  granular implementation and suitable suboutcomes. Ordinary engineering decisions
  do not require repeated coordinator approval. Do not create busywork to spend quota.
- Use lightweight deterministic complexity decisions when useful; consult an
  advisory classifier such as Jev for ambiguous cases. Classify once per outcome,
  reconsider when evidence changes, and allow abstention or escalation. This does
  not qualify the historical Jev classifier as an autonomous production router.
- Briefs say where outputs go: bulk in an artifact set from `agentops artifacts new`,
  checkouts as registered worktrees under `<repo>.worktrees/`
  ([worker brief](worker-brief.md)). At closeout every set the outcome created is
  retired, promoted or re-dated with a reason (`agentops artifacts report`).
- Keep one declared integration owner for overlapping paths and target-branch
  writes. Preserve repository acceptance checks, independent review requirements,
  data restrictions and effect authority. Select required native models explicitly.
- Assess accepted outcomes, coordinator effort, review findings, repairs and elapsed
  time in normal closeouts. Label estimates and unknowns; avoid duplicate reporting.
  Keep guidance aligned with observed results and mark retired patterns with reasons.

## Workflow learning amendment (operator direction, 2026-11-15)

- Requirements and independently maintained acceptance criteria define the outcome;
  implementers own implementation design, decomposition and repair. Resolve real
  product/interface/authority ambiguities; do not default to a more prescriptive spec.
- Do not use line counts or fixed attempt counts as default delivery-quality gates.
  Review brevity and simplification together with correctness and maintainability,
  with concrete findings rather than nits or code compression. Resource deadlines,
  effect boundaries and evidence of progress remain meaningful controls.
- Acceptance authors/reviewers own adversarial scenarios and oracle checks outside
  the implementer's allowance. Strengthen them when evidence reveals a gap; preserve
  criterion revisions, original failures and source bindings. Never weaken the
  outcome to pass, rewrite history, or silently reset an experiment.
- Every project should provide a cheap reproducible setup, focused checks and a
  representative development smoke path that any authorized agent can run. Verify
  the exact entrypoints and prerequisites early; fail promptly with actionable
  environment errors. Use expensive checks when they add evidence for the change.
- Scale concurrent work by dependencies, ownership and actual capacity. Keep the
  coordinator's context small through outcome references, compact checkpoints and
  worker/reviewer ownership; do not impose an arbitrary work-in-progress cap to
  compensate for poor context management.
- Assess, repair, record the chosen strategy and reassess it on subsequent real
  outcomes. Use [workflow-improvement](../../skills/workflow-improvement/SKILL.md)
  for recurring workflow problems. The [strategy record](../../docs/dispatch/assessments/2026-11-15-workflow-feedback.md)
  distinguishes implemented guidance from pending runtime and project rollout.

## Dispatched sessions (operator direction, 2027-01-01)

- Main interactive sessions stay with the operator on the workstation. Requested,
  scheduled and otherwise dispatched work goes through Sovite to the local
  inference cluster, where tooling and a full test environment are to be made
  available.
- Dispatched sessions have Claude or Codex in the coordinating role, responsible
  for the queue and for merging to main. Use a local model for implementation
  only when the operator asks for it.
- Coordinator's reading, binding until the operator changes it: under this
  direction only a dispatched Claude or Codex coordinator session may merge
  without a per-merge operator decision, in an admitted repository, and only
  through a pull request with required checks green, after a second fresh-context
  session with authority to reject accepts that revision. One integration owner
  per repository. This gives interactive sessions and implementation workers
  nothing, and no session merges work only it reviewed.
- As of 2027-01-01 no real repository is admitted and Sovite coordinator jobs
  cannot merge; existing gates still apply. See the
  [decision](../../docs/decisions/2027-01-01-dispatched-sessions.md); synthetic
  jobs: `agentops dispatch sovite submit`.

## Before anything goes to the user (operator direction, 2026-12-27)

- Before you ask the user for something, say that work waits on them, or end with a
  step left for them, load the `before-asking-the-user` skill. It says what to decide
  yourself and how to raise the rest so that it is kept and can be done quickly.

## Waiting on CI (operator direction, 2026-12-11)

- Never end a turn on "CI is queued" or "CI is running" with nothing to bring the
  session back. Start `agentops ci-wake` first (CI of `HEAD` on origin; `--pr N`,
  `--run ID`, `--repo forgejo:OWNER/NAME`), then end the turn.
- Codex: it detaches and resumes this thread with the result, plus one interim message
  when a run sits queued for 30 minutes. It needs network and the user systemd
  manager, so run it with escalation. Claude Code: run it as a background command;
  its exit wakes the session.
- On the interim message, find out what holds the runner; the waiter keeps running.
- A Stop hook enforces this in sessions that never read this rule:
  `hooks/ci-wake-guard.sh` (`agentops ci-wake guard`). It asks the forge about the pull
  requests the session opened or merged and the commits it pushed in the last six
  hours. If a run is queued or running and nothing will bring the session back (no
  waiter, running subagent or background command that polls CI), it blocks the
  stop once and names the command to start; it names the same runs to a session only
  once. CI of a merge commit or of main blocks only when the final message also says
  it is waiting for CI. When there is nothing to ask about or the forge does not
  answer, only a message that names CI as pending ("CI is queued", "waiting on CI")
  blocks. A running Codex subagent is not detected. If it is a false alarm, end the
  turn again: the second stop goes through.

Details: `/projects/dev/agentops/docs/dispatch/model-routing.md`, section
"Active dogfood practice (2026-11-04)". This instruction does not expand a session's
tool permissions or grant delegation when its runtime instructions prohibit it.
For unattended native workers with coordinator wakeup and a durable local result, use `agentops dispatch run` (see the dispatch-run section in model-routing.md).
