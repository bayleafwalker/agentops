# Agent-Ops Ecosystem

A reference for the `/projects/dev` agent-ops substrate: what each tool does, how they relate, how to deploy the system, and how to get started.

> **Current target architecture, realigned 2026-08-20:** native harnesses and
> runtimes execute agent work; Sprintctl uses advisory reservations plus
> expected-revision CAS; ActionQ retires as a host, and the authority-plane
> contract it carried is held as conformance tests in Vuoro (target state TS-19);
> Outctl is retired from active Vuoro scope. See
> [`native-runtime-federation-realignment-2026-08-20.md`](plans/agentops/native-runtime-federation-realignment-2026-08-20.md)
> and [`vuoro-system-shape.md`](architecture/vuoro-system-shape.md). Where they
> disagree, the [target state](plans/2026-09-17-target-state.md) wins.
>
> **Refreshed 2026-11-07:** `kctl` is retired (historical migration input only;
> estate plan EE-07) and the cockpit retired on 2026-09-16. Vuoro, vuoro-cloud,
> cred-broker and Sovite are listed below. Quickstart tracks no longer install
> `kctl`.

---

## What This Is

The agent-ops substrate is a set of small, composable tools that give one developer (with optional agent sessions) structured execution state, durable history, and an operator view over their work. Each tool owns exactly one domain. None of them replaces the others.

The core rule: **state ownership decides repo ownership.**

The companion target rule is: **a Vuoro client may understand transport and
presentation, but it does not carry the authoritative implementation of
substrate policy.** Domain ownership remains split even when one deployed
Vuoro process composes all domain adapters.

| Domain | Tool | Repo |
|---|---|---|
| Sprint and work-item state | `sprintctl` | [bayleafwalker/sprintctl](https://github.com/bayleafwalker/sprintctl) |
| Durable knowledge and artifacts | Vuoro workspace and `vuoro-knowledge` (`kctl` retired; historical migration input only, EE-07) | [bayleafwalker/vuoro](https://github.com/bayleafwalker/vuoro) |
| Repo-local audit and event ledger | `auditctl` | [bayleafwalker/auditctl](https://github.com/bayleafwalker/auditctl) |
| Retiring: writable queue/claim compatibility store and its historical data; no new work lands here | `actionq` | [bayleafwalker/actionq](https://github.com/bayleafwalker/actionq) |
| Native agent execution and session lifecycle | selected first-party harness/runtime | external integration boundary |
| Native harness telemetry and raw evidence | OpenTelemetry plus Langfuse (selected 2026-09-14)/object storage | deployment-selected, non-authoritative |
| Governed-work coordination and settlement (leases, takeover, stale-result rejection, verification), served MCP; not a runner, queue, model router or worker supervisor (TS-1) | `vuoro` | [bayleafwalker/vuoro](https://github.com/bayleafwalker/vuoro) |
| Operated hosting of the Vuoro server boundary (control plane, gateway, per-workspace runtimes) | `vuoro-cloud` | Forgejo `bayleaf/vuoro-cloud` (promotion authority); GitHub `bayleafwalker/vuoro-cloud` replica |
| Capability authorization, short-lived provider credentials, digest-bound effect-intent acceptance (`credctl` client) | `cred-broker` | Forgejo `bayleaf/cred-broker` |
| Execution owner under Vuoro: remote execution and model hosting as a workspace-owned capability ([accepted 2026-10-20](plans/2026-10-20-sovite-over-vuoro-cloud.md)) | `sovite` | [bayleafwalker/sovite](https://github.com/bayleafwalker/sovite) |
| Canonical skills, schemas, guidance and cross-repo plans (the cockpit UI retired 2026-09-16) | `agentops` | [bayleafwalker/agentops](https://github.com/bayleafwalker/agentops) |
| Kubernetes deployment | `appservice` | private — internal operations only |

These are siblings under `/projects/dev/`, not nested inside each other. `_artifacts/` is their shared output directory.

```
/projects/dev/
  sprintctl/
  kctl/                    # retired; historical migration input
  auditctl/
  actionq/                 # retiring
  actionq-dispatcher/      # tombstone; GitHub name actionq-dispatch
  outctl/                  # frozen discovery artifact; not a project member
  agentops/
  appservice/
  <consumer-repos>/
  _artifacts/              # host-local unless explicitly replicated
    <repo-id>/
      audit/
        events-YYYY-MM-DD.ndjson
      knowledge/
        knowledge-YYYY-MM-DD.ndjson
```

The agent cockpit was removed from the cluster (appservice #1647) and its source,
`apps/web`, was deleted on 2026-09-16 (`aa555d6`). The derived, read-only operator view is
now [`apps/operator-projection`](../apps/operator-projection), served at
`ops.apps.kotona.app`. Retired cockpit behaviour is in git history.

New repository adoption previously started from
`agentops/templates/dispatch/repository-baseline/`, retired 2026-09-17
(S2 item 6) with the rest of `templates/dispatch`; no successor baseline has
been published yet. Until one lands, follow `agentops/AGENTS.md` and the
skills a member repo selects directly.

`outctl` was retired from active Vuoro scope on 2026-08-16. Its repository is a
frozen discovery artifact, not an adjacent live component or project member.
New harness-evidence work belongs at the native runtime boundary and targets
standard OpenTelemetry plus Langfuse (selected 2026-09-14) and the
object-storage path. Those observations remain non-authoritative and follow the
[redaction and retention policy](architecture/harness-evidence-policy.md). The
receiver and Langfuse are deployed. Continuous export from native sessions is
still off, and [live acceptance](evidence/packets/2376-live-acceptance.json) is
incomplete.

---

## Tools

### sprintctl

**What it does.** Tracks sprints, work items, revisions, decisions,
dependencies, handoffs, and advisory reservations. A reservation makes
overlapping work visible; it is not a capability and does not prevent a second
reservation. Expected-revision CAS protects work mutation.

**When to use it.** Any time you want to know what is active, what is blocked, what has been decided, or what to work on next. Use it at the start and end of every session.

**Modes.** `local` uses the repository SQLite authority. Normal shared access
uses the served Vuoro adapter selected by the repository backend record;
normal-client direct PostgreSQL/`remote` mode is retired. Backend mismatch is a
hard error, not a silent fallback.

**Install.**
```bash
uv tool install /projects/dev/sprintctl --python python3
```

**Key commands.**
```bash
# Create and populate a sprint
sprintctl sprint create --name "Sprint 42" --status active
sprintctl item add --sprint-id 1 --track cli --title "Implement foo"

# Read live context (primary resume surface)
sprintctl usage --context --json
sprintctl session resume --json

# Reserve and complete work
sprintctl reservation reserve --item-id 1 --actor codex-session-1 \
  --role execution --session-id "$SPRINTCTL_RUNTIME_SESSION_ID" --json
sprintctl item show --id 1 --json   # read status_revision; re-read after each change
# --expected-revision is for local mode; served mode rejects it, so leave it out there
sprintctl item status --id 1 --status active --actor codex-session-1 \
  --expected-revision 'item:<uuid>@status:pending'
sprintctl item status --id 1 --status done --actor codex-session-1 \
  --expected-revision 'item:<uuid>@status:active'

# Record durable notes during work
sprintctl item note --id 1 --type decision --summary "Chose X over Y because Z"

# Render a committed snapshot
sprintctl render > docs/sprint-snapshots/sprint-current.txt

# Inspect overlapping advisory reservations
sprintctl reservation list --item-id 1 --json
```

**Key client settings.**

| Setting | Purpose |
|---|---|
| repository `.sprintctl/backend.json` | `local` or `served` normal-client selection |
| `SPRINTCTL_DB` | Path to SQLite file (local mode) |
| served endpoint/profile variables | Vuoro transport configuration; clients do not receive PostgreSQL authority credentials |

---

### kctl

> **Retired.** `kctl` admits no new operations; its data is historical
> migration input and durable knowledge moves to the Vuoro workspace and
> `vuoro-knowledge` ([estate plan EE-07](plans/agentops/2026-10-17-estate-evolution-plan.md)).
> This section is kept as a reference for reading old records only.

**What it does.** Reads sprintctl event streams and extracts two separate artifact types: durable knowledge (decisions, patterns, lessons, blockers resolved) and coordination knowledge (claim handoffs, ownership corrections, workflow improvements). It drives a review pipeline: `candidate → approved → published → rendered markdown`.

**When to use it.** At the end of a sprint or working session to capture what mattered. Not during active work — `kctl` is a read-only consumer of sprintctl; it never writes back into sprint state.

**Install.**
```bash
uv tool install /projects/dev/kctl --python python3
```

**Key commands.**
```bash
# Extract candidates from recent sprint events
kctl extract --sprint-id 42

# Review pipeline
kctl review list --status pending --json
kctl review approve --id 7
kctl publish --id 7

# Render committed knowledge markdown
kctl render > docs/knowledge-base.md

# Machine-readable status for agents deciding sprint actions
kctl status --json
kctl review list --status approved --json
```

**Artifact output.** Published knowledge writes to `<artifacts-root>/_artifacts/<repo-id>/knowledge/`. The agent cockpit read this path until it retired on 2026-09-16.

---

### auditctl

**What it does.** Records human, agent, git, sprintctl, and actionq events into a repo-local SQLite index and a durable daily NDJSON shard. The SQLite database is the fast query index; the NDJSON shards are the portable recovery artifact.

**When to use it.** Transparently, via git hooks and publisher integrations. Directly for manual decisions, custom events, or recovery (`rebuild`). Repos opt in by installing the hooks and setting `AUDITCTL_ARTIFACTS_ROOT`.

**Install.**
```bash
uv tool install /projects/dev/auditctl --python python3
```

**Artifact layout.**
```
<AUDITCTL_ARTIFACTS_ROOT>/_artifacts/<repo-id>/audit/events-YYYY-MM-DD.ndjson
```
`auditctl add` is an ordered, recoverable dual-write: SQLite insertion is held
uncommitted while the locked NDJSON append is fsynced, then SQLite commits. It
is not a fictional cross-store atomic transaction. A successful response means
both writes completed; a crash or lost response can leave an unknown outcome
that must be resolved by the audit repository's rebuild/recovery procedure.

**Configure a repo.**
```bash
export AUDITCTL_DB="$PWD/.auditctl/auditctl.db"   # auto-detected from git root if unset
export AUDITCTL_ARTIFACTS_ROOT="/projects/dev"
```

**Key commands.**
```bash
# Add events
auditctl add --type decision  --actor bayleaf  --summary "Chose SQLite for audit store"
auditctl add --type commit    --source git-hook --actor bayleaf --summary "Commit abc123" --ref sha:abc123

# Query
auditctl list --limit 20
auditctl list --type session.start --since 2026-01-01

# Export and recover
auditctl render --format ndjson
auditctl rebuild --from-ndjson /projects/dev/_artifacts/homelab-analytics/audit
```

**Valid ref prefixes.** `wi:`, `ka:`, `ad:`, `sha:`, `pr:`, `sprint:`, `capsule:`, `baseline:`.

**Git hook setup.** Copy the hook templates from `auditctl/hooks/` into a repo's `.git/hooks/` directory:
```bash
cp /projects/dev/auditctl/hooks/post-commit  .git/hooks/post-commit
cp /projects/dev/auditctl/hooks/post-merge   .git/hooks/post-merge
chmod +x .git/hooks/post-commit .git/hooks/post-merge
```
The hooks self-silence if `auditctl` is not on `PATH`, so they are safe to install on machines without the tool.

**Key env vars.**

| Variable | Purpose |
|---|---|
| `AUDITCTL_DB` | SQLite database path (defaults to `<git-root>/.auditctl/auditctl.db`) |
| `AUDITCTL_ARTIFACTS_ROOT` | Parent of `_artifacts/`; required for writes |

---

### actionq

**Status: retiring as a host.** No new execution, federation or placement work
lands here. The authority-plane contract it carried is held, with its conformance
tests, in Vuoro (`packages/vuoro-service/tests/conformance/`; target state TS-19).

**What remains.** ActionQ 0.1.26 removed `actionq-daemon`, all harness adapters,
worktree/session execution and the standalone HTTP server. The package still holds a
PostgreSQL action-lifecycle store with `actionctl`, its Vuoro adapter and a completion
outbox. That store stays writable for compatibility until the W5 database privilege
fence. Use its commands only for inspection, migration and compatibility.

**Install.**
```bash
uv tool install /projects/dev/actionq --python python3
```

**Owner-local inspection commands.**
```bash
actionctl check-compatibility
actionctl ls --status pending
actionctl show 1
actionctl events
```

Do not infer a current session or worker API from historical `session.*`
events. The session wrapper and server projection that produced those rows were
removed from owner source.

**Key env vars.**

| Variable | Default | Purpose |
|---|---|---|
| `ACTIONQ_URL` | required | PostgreSQL connection string |
| `ACTIONQ_SCHEMA` | `actionq` | Schema name |
| `ACTIONQ_MAX_CHAIN_DEPTH` | `3` | Max parent-child action depth |
| `ACTIONQ_RATE_LIMIT_PER_HOUR` | `20` | Hourly enqueue cap for `agent:` and `script:` producers |

---

### actionq-dispatcher

**Status: inactive retirement tombstone.** Release 0.2.0 (`510822a`, tag
`actionq-dispatcher-v0.2.0`) retains the `dispatcher-once` console-script name
only. Every invocation exits nonzero with an actionable retirement message; it
does not resolve an executable, spawn a process, read configuration, or access
a queue.

Do not install or schedule this package for new work. On a host that still has
the pre-retirement launcher, an operator may upgrade once to 0.2.0 so stale
callers fail clearly, then uninstall it after the callers and services are
removed. This is a migration operation, not a functioning compatibility mode.
Historical implementation remains in Git history and the
`actionq-dispatcher-v0.1.2` tag.

---

## Deployment

All live Kubernetes manifests live in `appservice/clusters/main/kubernetes/apps/`. The tool repos may include example manifests in `deploy/examples/` but `appservice` is the deployment source of truth. `appservice` is a private, internal-operations-only repo and is not published under `bayleafwalker`.

### PostgreSQL

Clusters declared in appservice for the work substrate:

- `vuoro-postgres` (namespace `vuoro-shared`): the served authority behind `vuoro-shared`.
- `sprintctl-cnpg-main` (namespace `vscode`): the legacy direct-access sprintctl database.
  Client write access is revoked. Do not point a client at it.

`actionq-cnpg-main` was removed in S2 item 7. Clients use the served Vuoro
profile; do not set `SPRINTCTL_URL`.

### Devbox retirement gate

gitops-nixos no longer declares `actionq-dispatch.service`; its `actionq-retirement`
flake check fails if the unit returns. Do not start, reinstall or repin it: ActionQ has
no matching daemon entry point. Source state does not prove a host has switched to that
configuration; check the host before calling it retired there.

### Artifact Root

`_artifacts/` is a sibling directory of the project repos under `/projects/dev`.
It is semi-ephemeral and host-local unless explicitly copied and hash-verified;
its path is not evidence of cross-host durability. Durable references belong in
the owning served systems.

```
/projects/dev/_artifacts/
  homelab-analytics/
    audit/
      events-2026-04-26.ndjson
      events-2026-04-27.ndjson
    knowledge/
      knowledge-2026-04-26.ndjson
  sprintctl/
    audit/
    knowledge/
```

The TrueNAS NFS copy of the workspace is tombstoned; never work there. Its consumer
inventory is kept in appservice.

---

## Quickstart

### Track A: Sprint workflow only

Suitable for any repo that wants structured execution state without queue dispatch or audit publishing.

```bash
# 1. Install
uv tool install /projects/dev/sprintctl --python python3

# 2. Configure (add to repo .envrc, or direnv allow after editing)
export SPRINTCTL_BACKEND=local
export SPRINTCTL_DB="$PWD/.sprintctl/sprintctl.db"

# 3. Create a sprint
sprintctl sprint create --name "Sprint 1" --status active
sprintctl item add --sprint-id 1 --track cli --title "Bootstrap tooling"

# 4. Work loop
sprintctl usage --context --json      # check context at session start
sprintctl reservation reserve --item-id 1 --actor me --role execution \
  --session-id "$SPRINTCTL_RUNTIME_SESSION_ID" --json
sprintctl item show --id 1 --json     # read status_revision; re-read after each change
# --expected-revision is for local mode, as configured here; served mode rejects it
sprintctl item status --id 1 --status active --actor me \
  --expected-revision 'item:<uuid>@status:pending'
# ... do work ...
sprintctl item note --id 1 --type decision --summary "Decided on X"
sprintctl item status --id 1 --status done --actor me \
  --expected-revision 'item:<uuid>@status:active'

# 5. Record durable lessons as structured sprint events (kctl is retired)
sprintctl event add --help            # fields go in the --payload JSON
sprintctl render > docs/sprint-snapshots/sprint-current.txt
```

---

### Track B: Add audit publishing

Extend Track A with `auditctl` to capture commits, merges, decisions, and session events as repo-local NDJSON artifacts.

```bash
# 1. Install
uv tool install /projects/dev/auditctl --python python3

# 2. Configure (add to .envrc)
export AUDITCTL_DB="$PWD/.auditctl/auditctl.db"
export AUDITCTL_ARTIFACTS_ROOT="/projects/dev"   # writes under /projects/dev/_artifacts/<repo-id>/

# 3. Install git hooks
cp /projects/dev/auditctl/hooks/post-commit .git/hooks/post-commit
cp /projects/dev/auditctl/hooks/post-merge  .git/hooks/post-merge
chmod +x .git/hooks/post-commit .git/hooks/post-merge

# 4. Add manual events
auditctl add --type decision --actor me --summary "Chose X over Y"

# 5. Verify artifacts
auditctl list --limit 10
ls /projects/dev/_artifacts/<repo-id>/audit/
```

Commits and merges now land in the daily NDJSON shard automatically. (The cockpit that once read these shards retired on 2026-09-16.)

---

### Historical Track C: queue-dispatched agent sessions (superseded)

This was the queue-era adoption track. Its implementation is preserved in Git
history, not as executable current guidance. Remove old schedules and units;
do not install, invoke, or smoke-test `dispatcher-once`, and do not replace it
with `actionq-daemon --once`. New work starts through the selected native
runtime.

---

## Repo Boundaries (Reference)

| Repo | Owns | Does not own |
|---|---|---|
| `sprintctl` | Sprint state, work items, revisions, decisions, dependencies, advisory reservations | Native session lifecycle, telemetry, audit events |
| `kctl` | Retired: historical knowledge records, read-only migration input (EE-07) | Any new operation |
| `auditctl` | Repo-local audit index, NDJSON shards, git hook templates, the central audit schema and its Vuoro adapter | Sprint state, knowledge graph, running the central database |
| `actionq` | Retiring: writable queue/claim compatibility store and its historical data | New execution or federation work, Sprint state, knowledge, audit internals |
| `actionq-dispatcher` | Inactive fail-closed retirement tombstone | Dispatch, queue access, process launch, federation, or workflow policy |
| `agentops` | Canonical skills, schemas, guidance, cross-repo plans | Substrate state (reads only), execution, model choice |
| `vuoro` | Coordination and settlement semantics, contracts, served MCP, workspace knowledge | Running workers, queues, model routing |
| `vuoro-cloud` | Operated hosting: control plane, gateway, tenant runtimes, signed promotion | Sprintctl, ActionQ, Auditctl or Kctl authority logic |
| `cred-broker` | Credential authorization, decision receipts, effect-intent acceptance | Stored credential values, work state |
| `sovite` | Execution owner: leases on its execution queue, model bindings, grants, qualification | Vuoro coordination authority, tenant isolation outside its capability |
| `appservice` | Live Kubernetes manifests, CNPG clusters, secrets (private repo) | Application logic |

The boundary rule: work state and its mutation revisions belong to Sprintctl;
native execution belongs to the selected runtime; coordination and settlement
semantics, evidence requirements and acceptance contracts belong to Vuoro.
Auditctl keeps audit records. Derived views such as `operator-projection` read owner
APIs and gain no raw database or execution authority.
