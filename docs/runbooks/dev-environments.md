# Dev environments: per-host setup

On-demand reference moved out of the always-read workspace `AGENTS.md`. Read it when you
are setting up or repairing a host, not at session start. The legacy vscode-shell pod was retired
(appservice d66d397f, 2026-07-30); its setup notes are in git history.

## devbox-vm

- Plain NixOS VM; `/home/agent` and `/projects/dev` persist. System packages come from
  `gitops-nixos/hosts/devbox/` (no sudo; deploy through the infra path).
- Python tools: `uv tool install 'name[extras] @ /projects/dev/<repo>/'` as `agent`
  (lands in `~/.local/bin`). sprintctl needs the `served` extra
  and Python 3.12 or later. The `remote` extra is for database administration only.
- No cluster tools and no Talos/TrueNAS reach. Its auto-loaded guidance is
  `templates/workspace/CLAUDE.devbox.md`.
- Shared agent assets: run the tracked `/projects/dev/agentops/scripts/sync-devbox.sh`
  with `--dry-run` first, then `--apply` after reviewing the plan. It syncs shared
  guidance, Claude hooks and scripts, `templates/workspace` and project schemas; it
  merges the devbox's `settings.local.json` files and syncs the devbox cost log. It
  never syncs Git state, source, `.envrc` state, secrets, worktrees or tool installs,
  and never deletes remote files.

## Shared outcome-routing practice

The source for the operator's 2026-11-04 dogfood instruction is
`templates/workspace/outcome-routing.md`. Workstation user-level entry points are:

- Codex: `~/.codex/AGENTS.md` instructs sessions to read that source before work.
- Claude Code: `~/.claude/CLAUDE.md` imports that source with `@/absolute/path`.
- OpenCode: `~/.config/opencode/AGENTS.md` instructs sessions to read that source.

These are host-persistent loaders, not replicated installations or proof of runtime
adherence. Install the short reference on each host using its own checkout path,
preserving existing instructions. Avoid replacing a complete native config merely
to add guidance. The workspace AGENTS template also references the same source.
Before rendering it, inspect existing drift so unrelated local guidance is not
silently replaced. Running sessions must reread the source or restart; do not claim
that an edit to an instruction file updates an already-running session's context.
Normal task closeouts provide the dogfood assessment; a separate benchmark or
telemetry project is not required.

### Skills every session has

`agentops user-skills install` (first with `--dry-run`) links the shared skills, now
`before-asking-the-user`, from `user-skills/` in the main
checkout into the folder where each tool looks
for a user's skills. `agentops user-skills remove` takes the links away again. Run it
once per host, and again only when a skill is added to the list; a changed skill
arrives with the checkout.

- Claude Code reads `~/.claude/skills`, Codex `~/.agents/skills`, and OpenCode both of
  these and `~/.config/opencode/skills`.
- Codex 0.176 and later shows the model only the names of skills, no descriptions. So
  the name must say when to use the skill, and `outcome-routing.md` points to it.
- A sandbox that shows OpenCode only `~/.config/opencode` still has the skill if it
  resolves links there, but no `agentops` command. The skill then says to put the
  request in the final message.

### Dispatch run CLI rollout

`agentops dispatch run` is delivered as `scripts/dispatch_run.py` through the
source checkout and `bin/agentops`. On each host, update its independent
`/projects/dev/agentops` checkout with
`git -C /projects/dev/agentops pull --ff-only origin main`, then ensure
`~/.local/bin/agentops` points to that checkout's `bin/agentops` (for example,
`mkdir -p ~/.local/bin && ln -sf /projects/dev/agentops/bin/agentops ~/.local/bin/agentops`).
This pull and symlink are the CLI rollout. Separately, the tracked
`/projects/dev/agentops/scripts/sync-devbox.sh` distributes shared guidance, hooks
and workspace templates to devbox; run it with `--dry-run` first and review the
changes before `--apply`. It does not install or update the CLI. These are operator
rollout commands; source changes do not run them.

## Kajo conversational persona

The canonical source is `templates/workspace/kajo.md`. It carries generic
human-facing conversational guidance; private history and personal memories
belong in their authorized stores. Task roles, permissions, verification,
acceptance and required output formats remain unchanged.

### Additive native loaders

On each host, verify that its own checkout contains the source. Back up and
inspect the existing user-level instructions, then add one reference only if
absent. Preserve the rest of each file. Adjust the absolute source path when
that host's checkout is elsewhere.

| Native entry point | Additive instruction |
|---|---|
| Codex: `~/.codex/AGENTS.md` | Read `/projects/dev/agentops/templates/workspace/kajo.md` and apply its human-facing conversational guidance. |
| Claude Code: `~/.claude/CLAUDE.md` | `@/projects/dev/agentops/templates/workspace/kajo.md` |
| OpenCode: `~/.config/opencode/AGENTS.md` | Read `/projects/dev/agentops/templates/workspace/kajo.md` and apply its human-facing conversational guidance. |

These follow the existing outcome-routing loader pattern. Keep the canonical
body in one place rather than pasting it into each native file. They do not
establish a change to Claude Desktop chat; report any app-level preference or
style change separately.

The workspace template also loads the source. Before updating
`/projects/dev/AGENTS.md`, run
`python3 scripts/render_workspace_agents.py --check` from this host's agentops
checkout and inspect any drift. Preserve unrelated local guidance in its
appropriate source before using `--apply`, then rerun `--check`.

The existing workstation-to-devbox sync can transfer workspace guidance and
templates through its documented dry-run/apply procedure. It does not install
the user-level loaders above. Repository changes alone update no host or running
session; install and verify each accessible host separately.

### Activation and rollback

Report the source revision, host loader and observed session separately:

1. Verify the host's source file and the added loader by reading them back.
2. In a new session, or a running session explicitly asked to reread guidance,
   observe the source being loaded where native tooling exposes that evidence.
   Keep automatic discovery and an explicit read distinct. If load evidence is
   unavailable, report it as unverified.
3. Check an ordinary reply and a task with a required output format. Treat this
   as a bounded behaviour observation, not a guarantee of future adherence.

For rollback, remove only the added native references. Revert the shared
guidance change and regenerate the workspace file on each affected host after
checking for drift. Preserve unrelated instructions and the pre-change backups.

## Session telemetry

`agentops estate status --env infra --json` reads the infrastructure host's
identity, NixOS version and public `/var/lib/maintenance-health/health.json`.
Maintenance summaries retain the next scheduled execution and the incident's
start/severity, including the collector's once-per-incident budget escalation.
Malformed schedule or escalation fields remain unknown evidence.
It installs nothing on infra and requires no agent tools or served-client
credentials there. Workstation status also consumes its persistent report.
Missing, malformed, foreign-host, future-dated or more-than-thirty-minute-old
reports remain unknown and block an all-clear maintenance answer. Reports carry
collection time, latest complete success and per-job incidents; cleared systemd
failed-unit state is not recovery evidence. Restore/rollback readiness remains
a separate qualification. The collector and its `maintenance-health/v1` contract
belong to gitops-nixos (`docs/runbooks/maintenance-health.md`).

`log-session-cost.sh` (Stop) appends cumulative per-session snapshots to
`/projects/dev/.claude/session-costs.jsonl`, and `gate-log.sh` (PostToolUse) records gate
commands. Rows supersede: reduce to the newest row per `session` before aggregating.
Summary: `agentops/hooks/cost-summary.sh [project]`.

## Hook wiring

Run `/projects/dev/agentops/bin/agentops check-hook-wiring` to check workspace,
project and user configurations for Claude and Codex. The scan includes ignored
settings files, executable hook paths and the relative decision-telemetry library.
Exit 1 means wiring is incomplete; exit 0 means every inspected command resolves.
This is a wiring check, not proof that a runtime dispatched a hook.

Run the same command with `--apply` to restore missing aliases to the canonical
`agentops/hooks/` scripts and their `lib/` directory. It preserves existing custom
scripts and never changes command text or guard policy. It also removes redundant
project Stop registrations when the identical cost hook already runs globally.
The global registration and other project settings stay intact.

Workstation Codex user hooks are a Home Manager out-of-store link to that canonical
directory. Workspace aliases under `/projects/dev/.codex/hooks/` and
`/projects/dev/.claude/hooks/` are host-persistent; the scripts and repair tool are
cross-host-replicated in Git. Repair on each host separately. A configured script
that is missing can produce exit 127; a present but non-executable script produces
exit 126. Keep the SessionStart context hooks and their dependencies together.

## Evidence and durability background

Rationale for the durability table in the workspace `AGENTS.md`:
`docs/plans/agentops/operative-position-durability-2026-08-29.md`. The shard append-only
check was retired with `templates/dispatch` on 2026-09-17 (S2 item 6) and restored
under TS-6 at `scripts/check_append_only_shards.py`, run by
`.github/workflows/protected-paths.yml` and `append-only-shards-push.yml`. The producer inventory instrument is a
catalog query (TS-12 of `docs/plans/2026-09-17-target-state.md`):
`agentops producer-catalog build` reads the contract schemas, auditctl vocabularies,
audit stores, shards and JSON files once, from the repository root; `agentops
producer-catalog query` (`--json`, `--fail-on STATES`) answers from that catalog alone
and says when it was built, so rebuild before relying on it. The catalog holds private
paths: it defaults to `$XDG_STATE_HOME/agentops/producer-catalog.sqlite`
(`~/.local/state`), mode 0600, and is never committed.

## Audit shards

auditctl hooks append NDJSON shards at `_artifacts/<repo>/audit/events-YYYY-MM-DD.ndjson`
inside each checkout under `/projects/dev`. The Stop hook records into the repository the
session is working in (the event's `cwd`, a worktree mapping to its main checkout), not the
one it was launched in: when that differs, it drops the launch checkout's direnv
`AUDITCTL_DB` / `AUDITCTL_ARTIFACTS_ROOT` pins for that write (agentops#2547).

An existing workspace ledger also supplies a capture scope when it declares
its identity in `.auditctl-id` and `.auditctl/auditctl.db` has a SQLite file header.
For `/projects/dev` the declared identity is `dev`, preserving the historical
scope. The identity file is host-persistent workspace configuration; it does not
turn the parent folder into a Git repository. Workspace observations drop
inherited pins for nested checkouts even when the hook runs in the workspace
and `DIRENV_DIR` is absent. Pins outside the launch/workspace trees remain
explicit overrides. Empty `.git` directories, empty index files, invalid event
paths and uninitialized folders do not opt into routing. This prevents sessions
at `/projects/dev` from filing their observations into `agentops` while leaving
the `dev` ledger stale. Historical observations keep their original identity
and location; this changes future capture only.

**Shards are no longer committed to repositories.** On 2026-09-30 the operator replaced
the hourly `audit-shards-commit` timer with an independent archive (gitops-nixos
`docs/runbooks/audit-persistence.md`, `modules/home/bayleaf/audit-shards.nix`): the
`audit-shards-collect` timer copies every checkout's shards into
`~/.local/state/agentops/audit-recovery` by file glob, without Git, and
`audit-shards-publish` replicates them to the private Forgejo repository
`bayleaf/audit-archive`. That archive is the successor to the repository-shard interim
arrangement of TS-6 until the S4 import (agentops#2485). Shards committed before the
cutover remain authoritative historical records and must not be rewritten; CI's
`check_append_only_shards.py` still guards them. New shards are gitignored here
(`/_artifacts/agentops/audit/`), as they are in every repository that used to commit them.

Do not commit shards by hand, and never inside an unrelated commit. A shard committed while
its UTC day is still open leaves the checkout modified as soon as the next event is
appended; that was the recurring dirty-tree symptom. To close a tracked shard that has grown
since its last commit, wait until its UTC day has ended and run the retained manual command
from gitops-nixos, which wraps `scripts/commit_audit_shards.py` and commits inside the
checkout the hooks write into:

```sh
commit-audit-shards --only <checkout> --dry-run
commit-audit-shards --only <checkout>
```

It commits only shard paths (`git commit --only`), only on the default branch, fast-forwards
first, never force-pushes, and lands through a pull request when the default branch is
protected. Its summary is `~/.local/state/agentops/audit-shards/last-run.json`. Run it in
the checkout itself: a shard committed from another clone or worktree leaves an
untracked or modified twin that makes the next `git pull --ff-only` abort.
