# Session mechanization contracts

Status: adopted for session-mechanization work (item #1106)

**Current ownership and capture direction (2026-10-30):** the artifact contracts
below remain historical readable formats; references to the ActionQ wrapper and
cockpit describe their original implementation programme. The
[current target state](../plans/2026-09-17-target-state.md) and
[operated-service ownership](../plans/agentops/2026-10-29-operated-agentic-service.md)
govern new execution work. The [capture-integrity implementation profile](../plans/agentops/2026-10-30-capture-integrity-and-export.md)
extends AE-01 native observations and PW-01/PW-05 continuation; it does not revive
those retired engines or change `session-capsule/v1`. In particular, a v1 UUID,
clean end or raw-artifact ref supplies no unrecorded coverage, egress permission
or cross-harness resume guarantee. No `session-capsule/v2` producer is declared.

These are the two agentops-owned artifact contracts named in
[`docs/plans/agentops/session-mechanization-plan.md`](../plans/agentops/session-mechanization-plan.md)
and classified in
[`docs/plans/agentops/state-event-command-matrix.md`](../plans/agentops/state-event-command-matrix.md).
Per the matrix's ownership rule, the Tier-0 session wrapper *mechanism* and
session lifecycle *state* are proposed as `actionq`-owned; agentops owns the
capsule/exhaust *contract* below, the cross-domain projection, the scribe, and
the cockpit surfaces that read it. Both artifact types are classified
**observation**: appendable offline, never authoritative on their own, never
silently discarded for a stale basis revision.

This document defines the contract only. It does not implement the Tier-0
wrapper — that remains the actionq-owned wrapper mechanism. Both consumers
are implemented: the canonical periodic scribe (item #1107,
`skills/session-scribe/SKILL.md` +
`scripts/session_scribe.py`) and the fresh post-session
reconciler (item #1108,
`skills/session-reconciler/SKILL.md` +
`scripts/session_reconciler.py`), which share one
durable cursor so neither path double-processes a capsule.

## Canonical schemas

- `session-mechanization/session-capsule.schema.json`
- `session-mechanization/reconciliation-proposal.schema.json`
- `session-mechanization/session-note.schema.json`
- `session-mechanization/session-completion-observed.schema.json`

All four mirror structure for editor support only. The dependency-free
semantic validator is normative:

```bash
python /projects/dev/agentops/scripts/validate_session_mechanization_artifacts.py --root .
```

Run against explicit paths, or let it discover `session-capsules/*.json`,
`reconciliation-proposals/*.json`, `session-notes/*.json`, and
`session-completions/*.json` under `--root`.

## session.completion-observed/v1

This ActionQ-owned observation is emitted when a harness/session reaches a
terminal fact. It is intentionally smaller than `session-capsule/v1` and does
not mean that an ActionQ action settled, reconciliation ran, a proposal was
accepted, or Sprintctl work completed. AgentOps owns the shared schema with
ActionQ review; ActionQ owns the session fact, identity, production, outbox,
and served log.

Canonical files:

- `session-mechanization/session-completion-observed.schema.json`
- `session-mechanization/session-completion-observed.example.json`

The stable idempotency identity is `event_id`. Retries and replay retain it.
`origin_stream_id` is installation-scoped and durable, and
`origin_sequence` is a transactionally allocated positive integer. A stream
position always denotes one payload digest; reuse with different bytes is
corruption and must be quarantined. Dispatch sessions require both
`attempt_id` and `action_id`; direct sessions set both to null. Unknown
additive fields are accepted within v1, but removing a required field or
changing any field's meaning requires a new version.

Terminal reason codes are closed in v1:

| Terminal kind | Allowed reason code | Exit-code rule |
|---|---|---|
| `succeeded` | `completed` | exactly `0`; never retryable |
| `failed` | `process-exit`, `start-failed` | `process-exit` is non-zero; `start-failed` may be null |
| `cancelled` | `cancelled` | null |
| `timed-out` | `timeout` | null |
| `usage-limited` | `usage-limit` | null |
| `end-inferred` | `crash-inferred` | null |

Timing is frozen at harness/session exit. `completed_at` is the observed
session fact and `observed_at` may be later during recovery. Publication and
alerting never wait for action settlement. A later settlement fact is a
separate correlated event.

Privacy is fail-closed: events contain no prompt, transcript, raw output,
environment, token/secret/credential, absolute path, claim proof, request
snapshot, or embedded capsule. `refs` are immutable, non-secret pointers;
`evidence` is counts and booleans only. Every explicit absence assertion must
be true. The dependency-free validator also rejects prohibited field names
inside otherwise permitted additive objects.

The ratified storage and delivery defaults are:

- producer outbox: ActionQ-owned SQLite in WAL mode with `synchronous=FULL`;
  enqueue and sequence allocation commit before completion is reported as
  recorded; compaction removes only durably acknowledged rows;
- server log: a distinct append-only ActionQ projection keyed by `event_id`,
  not an overloaded action-terminal ledger;
- first alert route: cockpit-only; delivered means durably present in the
  AgentOps cockpit projection, not that a browser was open;
- retention: independently configured for producer acknowledgements, ActionQ
  server events, AgentOps inbox events, and delivery receipts. No class may
  inherit another class's setting, and unacknowledged or quarantined producer
  rows are never age-pruned; and
- compaction and retention values are runtime policy owned by their domains,
  not wire-contract fields. Implementations must choose explicit finite
  values and expose backlog/oldest-row health before enablement.

## session-capsule/v1

Tier-0 mechanical session exhaust: what a harness-neutral session wrapper
recorded with no agent cooperation required. Created **once, at session end**
(clean or crash-inferred) — there is no partial or open capsule state in v1.

| Field | Rule |
|---|---|
| `capsule_id`, `origin_stream_id` | UUIDs. `origin_stream_id` is the producer outbox stream identity from `adr-outbox-sync-model`; a capsule never carries a remote-origin id. |
| `runtime_session_id` | Same field name and semantics actionq already projects in session summaries (`actionq/actionq/db.py:summarize_sessions`). |
| `repo.project` | Portable repo scope identifier (e.g. `agentops`). `repo.repo_id` is the optional minted UUID once dispatch manifests carry it. |
| `harness`, `model` | `harness` is a free string, deliberately not an enum — the wrapper must work for any harness, including `manual` for human-only sessions, which also sets `model` to `null`. |
| `actor` | Who ran the session. |
| `target` | Null, or `{rank, ref}` per the Tier-1 ranking in the mechanization plan. `ref` uses the prefixed vocabulary from [`dispatch-manifest.md`](dispatch-manifest.md) (`wi:`, `sprint:`). Only `rank: explicit` may pair with an automatically acquired claim. |
| `claim` | Null, or the claim held during the session (`claim_id`, `work_item_id`, `claim_type`, `acquired_automatically`). |
| `starting_watermark` | `{ingest_offset, age_seconds}` — the remote projection watermark visible at session start, so a reconciler knows how stale the session's view was. |
| `started_at`, `ended_at`, `end` | `end.kind` is `clean-end` or `end-inferred` (crash recovery); `end.reason` and `end.exit_code` are nullable. |
| `git` | `base_commit`, `head_commit`, `commits[]`, `branch`, `worktree`, `dirty`, `patch_digest` (required sha256 when `dirty`), `diff_stat`, `touched_paths[]`. |
| `verification` | Array of `{command, result, evidence_ref}`; `result` is `pass`, `fail`, `error`, or `skipped`. |
| `privacy` | `raw_transcript_captured` (bool) and `raw_transcript_ref` (must be null unless captured). Raw prompts and transcripts stay opt-in private artifacts with explicit retention — a capsule never embeds transcript content, only a pointer when one was deliberately captured. |

## reconciliation-proposal/v1

A reviewable artifact produced by the canonical periodic scribe or a fresh
post-session reconciler. **The scribe is not `scribectl`** — see fact 10 of
[`ops-upgrade-reconciliation-2026-07.md`](../plans/agentops/ops-upgrade-reconciliation-2026-07.md).
A proposal never mutates authoritative state; acceptance executes as normal
sprintctl authority commands (`item.done`, `item.transition`, `sprint.activate`,
etc. — see the matrix's sprintctl table).

| Field | Rule |
|---|---|
| `proposal_id` | UUID. |
| `dedup_key` | Stable string so the scribe does not repeatedly rediscover a rejected proposal. |
| `source_capsules` | One or more `{runtime_session_id, capsule_ref}`; `capsule_ref` is an `artifact` kind ref to the source `session-capsule/v1`. |
| `evidence_refs` | Immutable refs (same `kind` vocabulary as `capability-receipt.schema.json`: `git-commit`, `sprint-event`, `document`, `verification-result`, `release`, `artifact`). |
| `basis` | `{observed_revision, current_revision}` — the target aggregate's revision when evidence was gathered versus now. Equal when nothing else advanced it meanwhile. |
| `classification` | One of the six outcomes the mechanization plan lists: `link-existing-item`, `mark-item-advanced`, `propose-completion`, `flag-conflict-or-duplicate`, `propose-new-item`, `incidental-no-change`. |
| `target` | Null only when `classification` is `incidental-no-change`; otherwise `{kind, ref}`. |
| `proposed_commands` | Empty only when `classification` is `incidental-no-change`; otherwise one or more `{command_type, params}` — the sprintctl authority commands to run on acceptance. |
| `confidence` | `{level: high\|medium\|low, rationale}`. |
| `lifecycle` | `{state: pending\|accepted\|rejected\|superseded, decided_at, decided_by, rejection_reason, superseded_by}`. A `pending` proposal carries no decision fields; `rejected` requires `rejection_reason`; `superseded` requires `superseded_by`. |

`incidental-no-change` is a first-class outcome, not an omission — the
mechanization plan is explicit that not every session should create backlog
activity, but every code-bearing session should eventually receive a recorded
reconciliation outcome.

### Agentops execution sidecar

Proposal acceptance and sprintctl command success are deliberately separate
facts. The cockpit executor persists its internal runtime record at
`reconciliation-executions/<proposal-id>.json` with
`schema_version: reconciliation-execution/v1`. This is an agentops-owned
sidecar, not a third cross-repository proposal contract. It contains:

- the proposal ID and deduplication key;
- overall state (`deferred`, `pending`, `succeeded`, `rejected`, `partial`, or
  `unavailable`);
- executor actor, timestamps, and attempt count; and
- an ordered command list with deterministic `request_event_id`, command type,
  aggregate ID, basis revision, non-secret payload, attempts, and the
  correlated sprintctl decision or availability error.

The sidecar never stores claim tokens or other authority credentials. A
terminal accepted/rejected command is not resubmitted. An unavailable or
crash-interrupted command is retried with the same request UUID, allowing
sprintctl to return the original atomic decision. The shared
`reconciliation-proposal/v1` remains unchanged so producers do not need to
understand executor runtime state.

### Cockpit lifecycle sidecar

The source proposal is immutable evidence. Cockpit records an operator's
accepted or rejected decision as
`reconciliation-lifecycles/<proposal-id>.json`, with
`schema_version: reconciliation-lifecycle/v1`, the proposal ID, deduplication
key, and lifecycle object. The sidecar is checked against the immutable
proposal identity before it is read or written. This lets deployment place
operator-write state on a dedicated durable volume without widening the
producer artifact mount; reconciliation readers overlay the sidecar when they
render state.

## What this contract does not decide

- Which outbox transports these artifacts (actionq's Tier-0 wrapper, or a
  direct agentops-owned channel) and which `record_type` string classifies
  them as `observation` in a producer's taxonomy. That is an integration
  decision for whichever repo implements the wrapper (proposed: `actionq`)
  and is out of scope for this contract.
- Where finalized artifacts are stored. This contract does not mandate it,
  but the shipped scribe implementation (`session_scribe.py`) operates
  against `_artifacts/<repo>/session-capsules/*.json` and
  `_artifacts/<repo>/reconciliation-proposals/*.json` by analogy with
  capability receipts — treat that as the working convention until a Tier-0
  wrapper decision says otherwise.
- The scribe's internal durable-cursor bookkeeping (which session exhaust it
  has already consumed) — that belongs to the scribe implementation (#1107),
  not to the proposal artifact it emits.

## Planned: session-note/v1 (not yet in this contract)

**Superseded by item #1213 (schema, matrix row, and validator discovery
shipped) — see the `session-note/v1` section below.** Original text kept for
history:

A third artifact type, **session-note/v1** — agent-authored semantic
handover/summary/outcome notes, the cooperative counterpart to the capsule's
no-cooperation mechanical exhaust — is planned in
[`session-note-contract-plan.md`](../plans/agentops/session-note-contract-plan.md)
(status: ratified 2026-07-23). Its schema section, matrix row, and validator
discovery land with that plan's build items (#1213–#1215); until then this
document defines only the two contracts above.

## session-note/v1

Agent-authored semantic handover/summary/outcome note, the cooperative
counterpart to `session-capsule/v1`'s no-cooperation mechanical exhaust. The
contract, matrix row, and validator discovery shipped with #1213. **Writer/
reader tooling and the session-handover skill shipped with #1280** (tracked
as #1214 in the original plan numbering) —
`scripts/session_notes.py` and
`skills/session-handover/SKILL.md`. Hook wiring and
coverage automation remain #1281 (#1215 in the original plan numbering).

| Field | Rule |
|---|---|
| `note_id`, `origin_stream_id` | UUIDs, same semantics as `session-capsule/v1`. |
| `runtime_session_id` | Nullable — manual sessions exist. |
| `repo.project` | Same rule as `session-capsule/v1`. |
| `note_kind` | `handover`, `summary`, or `outcome` — deliberately only three; `governance` and `process-observation` kinds were considered and deferred pending a demonstrated consumer. |
| `target_refs` | Zero or more prefixed refs from the `wi:`/`sprint:` vocabulary ([`dispatch-manifest.md`](dispatch-manifest.md)). |
| `capsule_ref` | Nullable `artifact`-kind immutable ref to the session's capsule, when one exists. |
| `created_at` | RFC 3339 timestamp. |
| `supersedes` | Nullable note ref, forming the repeated-`/clear` chain. Chains are not assumed linear: concurrent sessions can produce multiple heads; the resolver (#1214) tiebreaks on newest `created_at`, then `note_id`. |
| `body` | Markdown, capped at 16 384 bytes (16 KiB) so notes stay handover-sized, not transcript-sized. |
| `privacy` | Same shape and rule as `session-capsule/v1`'s privacy object: a note is deliberately authored content, but it must never embed transcripts or credentials. |

Classified **observation** in the matrix: appendable offline, never
authoritative, never discarded for a stale basis revision. Working storage
convention, by analogy with capsules: `_artifacts/<repo>/session-notes/*.json`
(not yet mandated — see "What this contract does not decide" above).

Naming rationale, recorded because the originating requirement
(`docs/plans/trace-originating-req.md`) uses the word "trace" for this need:
`trace*` naming is deliberately **not** used. In this workspace it is
reserved for execution-shaped evidence work (the traceq commission), and in
industry usage "trace" means execution spans — both connote mechanical
capture, which is the opposite of this artifact's point. An authored
observation is a *note*.

## Related documents

- [`session-mechanization-plan.md`](../plans/agentops/session-mechanization-plan.md) — product direction, Tier 0/1/2, dogfooding metrics, cockpit surfaces.
- [`state-event-command-matrix.md`](../plans/agentops/state-event-command-matrix.md) — per-event classification and ownership.
- `sprintctl/docs/plans/adr-outbox-sync-model.md` — outbox, identity, and cursor model these artifacts ride on.
- [`dispatch-manifest.md`](dispatch-manifest.md) — the `wi:`/`sprint:`/`sha:`/`pr:` ref vocabulary reused in `target.ref`.
- `capability-receipt/v1` (retired 2026-09-17 with `templates/dispatch`; superseded by the metanarrative model, `model/README.md`) — the sibling artifact-plus-validator convention this contract followed.
