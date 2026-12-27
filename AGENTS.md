# Agentops Agent Guidance

Shared environment guidance: `/projects/dev/AGENTS.md`. agentops is a **public** repo.

## Ownership

Canonical source for dispatch skills, manifest/verification schemas, sync utilities,
and cross-repo guidance (`docs/`). It does not own sprint, queue, knowledge, audit or
Kubernetes state. The agent-cockpit app (`apps/web/`) was retired and deleted in 2026-09.
`actionq-dispatcher` is only a tombstone.

## Commands

```bash
python scripts/sync_skills.py check --repo <repo> [--apply]    # --apply refuses dirty skill paths
python /projects/dev/agentops/scripts/validate_verification_artifacts.py --root .
python scripts/check_agent_skills_frontmatter.py    # no agent may preload skills
nix shell nixpkgs#nodejs -c uv run --no-project --with pytest --with pyyaml python -m pytest -q scripts/tests
bash hooks/tests/test-session-telemetry.sh
python scripts/render_project.py check --project <home-repo>/project.toml [--apply]
python scripts/materialize_project.py setup|sync --project <home-repo>/project.toml --folder <dir>  # dir outside every member repo
```

- Consumers opt in with one root `*.dispatch.json` plus `.agents/overlays/`; express
  differences as overlays, never copied skill bodies. Its `skills.selected` only says which
  skill trees `sync_skills.py` distributes. Which skills a session used is recorded in its
  binding; read it with `agentops session-binding --read-skills <session> --transcript <path>`.
- Commit authored changes before `render_project --apply`; generated output goes in a
  separate `chore(render)` commit per member repo.
- Inspect declared `risk_surfaces` before touching queue, claim, lease, retry, recovery,
  projection, publication, reconciliation or backend-parity paths. `full` is a sequence,
  not repair authority.
- No raw database writes to another tool's store; go through its CLI or served API.
- This repo's work items are on served sprintctl (maintenance lane: sprint 559). The repo marker
  refuses the local backend, so run from here with `SPRINTCTL_BACKEND=served
  SPRINTCTL_VUORO_PROFILE=/projects/dev/agentops/environment-record/profiles/workstation-vuoro-shared.json`.
  The tracked `.envrc` sets both; `direnv exec /projects/dev/agentops sprintctl ...` loads it.
  Served mode ignores `--actor`: put attribution in tags (`agent:`, `model:`, `attempt:N`).

## Dispatch

- `docs/plans/2026-09-17-target-state.md` is the current agent-tooling and
  Vuoro direction: the target claims (TS-1..TS-20) that decide deployment,
  deprecation and retirement for this repo and its dispatch tooling. Read it
  before changing dispatch, model-routing, or project-workspace behaviour.
- Do not use the saved `.claude/workflows/vuoro-dispatch-*.js` for new work; follow the
  routing practice below. They no longer use ActionQ (items are held with sprintctl
  reservations), but nothing has readmitted them.
- Hybrid mode (cheap worker, coordinator keeps decisions) is retired as of S2 item 6
  (2026-09-17); its policy and driver were deleted with `templates/dispatch`. See
  `docs/runbooks/hybrid-dispatch.md` for the historical record.
- Model IDs and qualification are data in `model-routing.json`.
- Apply the operator's 2026-11-04 [routing dogfood practice](docs/dispatch/model-routing.md#active-dogfood-practice-2026-11-04)
  in current and resumed sessions: route whole outcomes by complexity, let workers
  plan and decompose, use native cheaper sessions including authorized OpenCode Go,
  and handle minor tasks directly when delegation costs more. Assess during real work;
  fix or retire ineffective patterns without a preliminary policy or benchmark project.

## Landing

- `gh pr merge --delete-branch` reports four independent outcomes as one exit
  status: `merge_result`, `remote_branch_cleanup`, `local_branch_cleanup`,
  `worktree_cleanup`. A failure message names one of them; it does not mean
  the merge failed.
- After any `gh pr merge` error, query PR state first
  (`gh pr view <n> --json state,mergedAt,mergeCommit`) and only retry the
  merge if the PR is still open. Retrying a merge that already succeeded is
  the actual failure mode this rule prevents.
- Local cleanup fails routinely when `main` is checked out in another
  worktree (`git worktree list`); that is a cleanup outcome, not a merge
  outcome. Clean up separately: `git worktree remove <path>`, then
  `git branch -d <branch>`.
- `agentops artifacts report --worktrees` lists the finished worktrees of all repositories
  and why the others stay; `retire --worktrees LIST` removes a confirmed list.
- If you cannot separate the outcomes at the call site, use
  `--delete-branch=false` and do the cleanup explicitly.

## Cloud routines

Writing or editing a prompt for a claude.ai Routine (scheduled/run-once cloud
session, `RemoteTrigger`/`schedule` skill)? Read
`docs/runbooks/cloud-routine-authoring.md` first: a routine whose job is a
judgement must end by opening a GitHub PR carrying it, even when there is
nothing to report, and must never be given a forge or served credential.

## Documentation

Keep policy, current implementation, history and plans distinct; mark superseded decisions
rather than editing history into guidance.

<!-- agentops-environment-pointer:start -->
See `.agents/environment.generated.md` for the active Vuoro environment's constraints and runbooks (agentops-managed; do not hand-edit).
<!-- agentops-environment-pointer:end -->
