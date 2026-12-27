# Operator requests from native runtimes

AgentOps provides one CLI and one stdio MCP adapter over Sprintctl's
`operator-request/v1` owner operations. The CLI command is
`agentops operator-requests`; the MCP server is
`agentops operator-requests mcp`. Both use the same bounded Vuoro client
adapter. The launcher uses `uv` and the committed script lock to install the
hash-pinned released `vuoro-client` in an isolated runtime; the system Python
need not contain that package. Install `uv` before configuring the command.
The first run needs access to the declared release and package sources; later
runs use the cached locked environment. Caller project configuration is ignored.
Sprintctl binds the authenticated principal and workspace, checks
revisions, and enforces operation scopes. Request packets remain untrusted
instructions and never grant effect authority.

For a step that one person must do, use [`agentops todo`](todo.md): it writes and
reads these requests in a simpler form.

## Configure a local runtime

Set `AGENTOPS_VUORO_PROFILE` in the native runtime's process environment to a
protected `vuoro-client-profile/v1` file for the intended development or
workstation environment. The profile selects the environment; its `file:`
credential reference is resolved by the released Vuoro client helper. Do not
put credential values in the profile, MCP configuration, a request packet, or
command arguments. A production target denied by the profile is refused.
The credential must already bind an authenticated principal and workspace for
request operations. A legacy unbound profile returns `identity-unbound`; select
an existing identity-bound profile rather than adding identity claims to input.

Copy `mcp/agentops-operator-requests.mcp.json` into a harness MCP configuration
and replace `/path/to/agentops` with the checked-out AgentOps path. The process
inherits `AGENTOPS_VUORO_PROFILE`. The server exposes finite tools named
`operator_request_publish`, `operator_request_get`, `operator_request_list`,
`operator_request_events`, `operator_request_revise`,
`operator_request_dependent_add`, `operator_request_dependent_withdraw`,
`operator_request_steps`, `operator_request_progress`, `operator_request_report_performed`,
`operator_request_attest`, `operator_request_decline`, and
`operator_request_supersede`. Each takes `repo_id` and an `arguments` object;
the owner catalog and operation schema remain the source of argument rules.

The request owner must advertise the requested operation. Older or otherwise
unsupported owners return `owner-capability-unavailable`; AgentOps does not
emulate request state locally. Calls also fail closed when the profile,
credential helper, service handshake, or transport cannot be used.

## CLI

Pass one JSON argument object from a file or stdin. For example:

```sh
agentops operator-requests invoke publish \
  --repo sprintctl \
  --arguments /secure/path/publish-operator-request.json
```

The object follows the operation's owner schema. A publish includes a stable
`req_` ID, a complete `operator-request/v1` packet, every dependent work/session
pair, and an idempotency key. Revision, progress, report, decision, and
attestation operations include the current expected revision. The service
validates these fields again; AgentOps does not treat a successful transport
call as evidence that the operator's requested work was performed.

Raw transcripts, credentials, authority claims, and identity claims are
refused in request arguments. Text that resembles common credential formats is
also refused. This is a screening check, not a general secret detector: keep
secret values and conversation transcripts out of all request text.
The packet's `execution.intended_identity` is descriptive routing context for
the operator's target account; it is not a claim about the current caller and
is allowed. The owner continues to bind the authenticated caller and authority.
CLI JSON input and MCP lines are bounded and reject duplicate keys, non-finite
numbers, invalid Unicode, and over-deep structures before opening the owner.

## Checking procedure steps

Use `invoke steps` or `operator_request_steps` with just `request_id`. Match
the ID, request revision and ordered step IDs to the current packet. Stop
if the owner lacks this read, the snapshots disagree or readiness is not
`open`. Progress writes require an owner that advertises both
`work.request.steps-v1` and `work.request.progress-v2`. Clients never fall
back to the legacy progress operation, including after a service rollback.

Before starting an unstarted step, check its preconditions and obtain any
required authority through the native flow. Record `in-progress` with
`invoke progress` or `operator_request_progress`, the reviewed
`expected_revision`, active work and session IDs, step ID, note and a fresh
idempotency key. Wait for the owner to accept the reservation. Reading the
packet and recording progress grant no authority to perform the action.

If the reply is lost, retry the same progress payload and key. A replay
confirms the record only. Reconcile the target before doing anything that
may already have taken effect, including on a step marked `self`. Leave
another operator’s step alone. Escalate conflicting history for manual
reconciliation. Record uncertainty when the outcome is unclear and verify
the target before recording completion.

## Deferring review

Use `invoke attention` or `operator_request_attention` with the request ID.
Join the result to the displayed request only when its ID and revision match.
Keep the request visible when attention is unavailable. A review indication
does not authorize an effect.

On explicit operator direction, `invoke defer` and `invoke defer-clear`
(`operator_request_defer` and `operator_request_defer_clear` in MCP) take
`request_id`, `expected_revision` and a new `idempotency_key`. Defer also takes
a `trigger`. Use `{"kind":"until","until":"2027-01-01T10:00:00Z"}` with a
future UTC deadline or `{"kind":"change","source":"build","observed_revision":"a"}`
with the exact source and revision on the blocker. These optional writes need
the owner's `work:evidence` scope. A lost reply requires the same key and
arguments. On conflict, reread the request and its attention before deciding
again. Neither operation enters the publication outbox or resolves a request.

## Checking an upgrade or rollback

Sprintctl 0.32.0 adds the following operations on Work35. Check the catalog of
the selected service after reconnecting. An installed SDK or a compatible
database schema alone cannot establish that an operation is available.

| Task | Required owner operations | If unavailable |
| --- | --- | --- |
| Review attention | `attention-v1` | Keep requests visible and treat deferral as unknown. |
| Defer or clear | `defer-v1` or `defer-clear-v1` respectively | Leave the request unchanged. |
| Coordinate a step | `steps-v1` and `progress-v2` | Pause before acting. Reconcile any earlier attempt with the target owner. |

All operation names in the table have the prefix `work.request.` Before an
upgrade, record the request and material revisions, active links, step states
and outstanding retry keys in the approved private record. Restart the local
MCP connection after the change. Reread the same IDs and investigate missing
links, regressed revisions or changed step ownership before resuming.
On rollback, keep clients that enforce exclusive starts. Older servers may
still accept unprotected writes from older clients. Pause those writers
until the owner can enforce coordination again. Preserve uncertain results
and never replay the external action to reconstruct a missing record.

## Runtime qualification limits

This adapter is a local stdio interface only. Claude Code and Codex local
installations must each be configured and exercised separately. Codex Cloud,
Claude hosted sessions, wake/resume behavior, and any mode without a local stdio
MCP client are not qualified by this source change. Session closure never
resolves a request. A performed report remains pending verification. The
owner exposes human attestation as its completion-basis
path; `work:approve` is required for attestation or decline, and that scope
does not authorize a protected effect.

## Continuation-ready fallback

When a native runtime cannot wake a successor, request a read-only fallback
packet after resolution:

```sh
agentops operator-requests continuation-ready --repo sprintctl \
  --request-id req_01JZZZZZZZZZZZZZZZZZZZZZZZ --profile /secure/path/vuoro-profile.json
```

The CLI commands `continuation-ready` and `invoke continuation` and the MCP
tool `operator_request_continuation` call the advertised
`work.request.continuation-v1` owner read. Each checks that the returned
request and repository match the call and that each reported ready link has a
matching work revision.
The request, resolution event and active work links share one owner snapshot.
An older owner without this capability is explicitly unsupported; the command
does not fall back to composing separate reads. It emits a fallback only for a
resolved request whose event identifies the owner's `resolved-human-attestation` basis. A `report-performed` result by
itself is refused. Active dependants are marked `continuation-ready` only when
owner freshness is current and their source work revision still matches;
others are marked `needs-refresh`. The packet contains request/work identity
and owner event coordinates, not attestation text or actor identity. It does not
wake a runtime, acknowledge delivery, change owner state, or replace reading the
full current request packet from the owner.

## Explicit principal receipt

A schema-30-capable owner may advertise `work.request.continuation-receipt-v1`.
The requesting principal may explicitly record a receipt for one dependant with
`work:write` using `invoke continuation-receipt` or the corresponding MCP tool.
Supply the request ID, resolution event revision, work item ID and expected work
status revision from the current owner packet. Choose an idempotency key and
reuse that same key with identical arguments when retrying the receipt. The owner
binds principal, workspace and session routing metadata; callers cannot supply a
session. An absent capability is refused. A receipt is a principal assertion,
not proof that a native session received, consumed or resumed the work; it grants
no effect authority. Same-key replay returns a historical receipt, not a new
freshness check. Status tokens cannot detect a return to an earlier status or a
description edit; reread current owner facts and verify required work material
before any action. Receipt is never recorded automatically by a read or retry.

## Offline publication outbox

For offline callers, the CLI provides a local outbox for `publish` only. It
stages content without contacting the owner; staged entries are explicitly
unsynced and confer no grant, owner acceptance, or completion. Stage only
complete request packets with the original stable `req_` request ID and
`idempotency_key`:

```sh
agentops operator-requests outbox stage-publish --repo sprintctl \
  --arguments /secure/path/publish-operator-request.json
agentops operator-requests outbox list
agentops operator-requests outbox deliver --profile /secure/path/vuoro-profile.json
agentops operator-requests outbox reconcile --profile /secure/path/vuoro-profile.json
agentops operator-requests outbox prune-acknowledged
```

Each publication requires 1–128 distinct work-item and session pairs.
Optional runtime IDs describe those links. Invalid links prevent staging.
An older malformed row remains visible and cannot be sent or acknowledged by
snapshot matching. Other rows can still progress.

Delivery is manual and sends the exact staged request ID, arguments, and
idempotency key back to the owner. The owner decides whether it is new,
already applied, stale, or conflicting. Only the owner response containing
exactly the matching `request_id`, a positive integer `revision`, and boolean
`replayed` marks the entry acknowledged. Once a publish call has started, a
transport failure or malformed acknowledgement moves the entry to `uncertain`
and further delivery skips it. Reconcile performs a repo-scoped owner `get`:
a matching current snapshot acknowledges it, and an explicit owner `not-found`
returns it to `pending`; changed or malformed snapshots and read/auth failures
leave it `uncertain`. `prune-acknowledged` removes acknowledged rows to free
bounded local storage.
The outbox never retries an effect, attestation, decline, or other operation.
It does not resolve ambiguous owner outcomes locally. Re-delivery after a
confirmed absence is explicit and relies on owner idempotency for the preserved
key.

The default path is `$XDG_STATE_HOME/agentops/operator-requests` or
`~/.local/state/agentops/operator-requests`; set
`AGENTOPS_OPERATOR_REQUESTS_OUTBOX` to choose another location. Storage is
limited to 200 rows and 1 MB, requires an owner-only directory and regular
singly-linked files, uses no-follow opens and atomic replacement, and refuses
obvious credential/transcript/authority/identity fields before writing. This
screen is not a general secret detector. The outbox is local plaintext; protect
the host account and do not stage confidential values. There is no automatic
background delivery, cross-machine sync, or native wake/resume integration.
