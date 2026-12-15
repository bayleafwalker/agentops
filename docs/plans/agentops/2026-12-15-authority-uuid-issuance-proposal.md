# Authority UUID issuance proposal

Status: proposed; it does not mint, adopt, or grant any authority UUID.

## Purpose

`authority-uuid-and-principal-binding.md` establishes the required end state:
an authenticated principal is authorized for an issued immutable repository
authority UUID, while a client repository name is only a routing hint.  It
deliberately leaves the registry location and minting authorization open.

The current served path has neither.  Vuoro accepts a caller's `repo_id` only
after matching it against signed name strings; Sprintctl persists work by that
name; and committed manifest UUIDs are self-asserted caches.  No component may
promote those cached values into authority merely by reading a manifest.

This proposal supplies a bounded R1 design and synthetic-test path. It
preserves the existing contract's migration and refusal rules; it does not
change them.

## Proposed R1 design and test path

The binding contract deliberately leaves the registry location and minting
authority as R1 implementation decisions. This proposal does not decide them
and does not authorize a live mint, adoption, grant, migration, or deployment.
It defines the smallest implementation shape that every candidate registry and
issuer must satisfy, and the synthetic qualification work that may proceed
before an owner selects one.

Whichever server-side registry is selected records one immutable UUID on an
immutable tenant identity. Its current `(project_id, repo_id)` is
display/routing metadata, not identity. A live binding, restore, or bootstrap
transaction may issue or adopt a UUID only through the selected privileged
authority, with an audit record naming the acting principal, transaction, prior
state, and resulting UUID. There is no client, manifest, gateway, or Sprintctl
API that creates a row on first use.

The issuer must resolve every repository covered by a grant in a transactionally
consistent registry and sign an exact, versioned
`repo_id -> authority_repo_uuid` map. Neither side of a map entry is accepted
from a request body. This keeps generic gateway forwarding safe: an opaque
request may select a display name only from the signed map, and cannot
introduce a UUID or repository outside it. Vuoro verifies the map, resolves a
routing hint through it, and puts only the resolved UUID in the downstream
invocation context. Sprintctl uses that verified context for durable authority
records and rejects an absent or mismatched UUID.

The UUID is globally unique, never reused, and belongs to the immutable tenant
identity rather than its mutable display name. A rename or recorded transfer
retains the identity and UUID; deleting an identity revokes future assertions
and does not reassign it. Two worktrees of one repository share one identity.
A canonical Git remote seen in two project records is evidence to review, not
proof of one tenant: without a recorded transfer/identity relationship, the
two bindings remain distinct and must not share a UUID. That follows from the
contract's one-UUID-per-tenant and duplicate-UUID refusal rules.

## Migration policy and cases

The migration is fail-closed and has no dual-write of work records.

1. In the selected server-side registry, add an immutable tenant identity and
   nullable, globally unique `authority_repo_uuid`, plus an immutable
   issuance/audit record. Existing rows remain unissued and cannot receive
   UUID-scoped assertions.
2. Review a finite adoption manifest outside clients.  Every proposed adoption
   records the binding identity, project, current repository display ID,
   canonical-remote evidence where available, proposed UUID, and approving
   principal.  A legacy `authority_repo_uuid` is evidence only: it is adopted
   only by this explicit act, otherwise the selected issuer mints a new UUID.
3. Make normal member/admin bind, restore, and bootstrap/commission flows call
   the same issuance gate.  A metadata upsert for an existing binding preserves
   its issued UUID; an `ON CONFLICT` path must never mint or replace one. This
   is design/test work until the registry and privileged actor are chosen.
4. Issue assertions with a versioned signed repository-authorities map only
   for issued bindings.  During compatibility, a name hint may route only after
   Cloud resolves it to the issued UUID.  An unissued binding fails
   `repo-unresolvable`; a forged or unknown UUID fails `repo-unknown`.
5. Vuoro adds the verified UUID to its invocation context and refuses wildcard
   repository grants, missing UUID grants, mismatched signed pairs, and
   request-supplied UUID fields.  It keeps the display name solely for owner
   adapter routing during the transition.
6. Sprintctl scopes authority commands and emitted authority references by the
   verified UUID, while retaining the display name as non-authoritative row
   metadata until a separately reviewed storage migration chooses otherwise.
   Its served adapter fails closed rather than falling back to an unset UUID.
7. Qualify synthetic bindings for two independent repositories and the
   shared-worktree case: the correct principal/binding succeeds; cross-
   repository routing and a forged UUID fail; a synthetic rename or recorded
   transfer preserves grants; an attempted duplicate issuance fails; a
   manifest-cache disagreement is reported as drift and never repaired
   automatically. The issuer, Vuoro decoder/context, and Sprintctl adapter run
   these compatibility and refusal tests together without issuing any live
   binding.
8. Remove name-form routing only after evidence shows no accepted caller still
   uses it.  The removal is its own compatibility decision and release.

## Decisions still required for live issuance

The authority boundary's isolated development and synthetic qualification can
proceed now. The contract, however, reserves exactly these R1 decisions before
any production issuer mints or adopts a UUID:

1. Which server-side component is the registry and assertion issuer (work
   database, control plane, or identity registry).
2. Which privileged principal and audited transaction authorize a live mint or
   adoption. The §3 requirement remains: every existing self-asserted value is
   individually adopted with a principal recorded, or replaced; manifests
   cannot self-adopt.

The registry selection determines its physical schema and exact migration owner.
It does not change tenant-uniqueness semantics: Appservice and Appservice
Recovery are one repository/worktree identity and thus one UUID; unrelated
project bindings cannot share a UUID merely because their remotes look alike.
The first live release remains separately gated on jointly qualified synthetic
compatibility/refusal evidence. No deployment follows from this proposal.

Until those decisions are made, the safe independent work is synthetic test
scaffolding, compatibility/refusal testing, and schema preparation that creates
no issued binding. Sprintctl must not invent a registry, and Vuoro must not
treat a manifest or caller field as an issued authority.

## Evidence

- `docs/contracts/authority-uuid-and-principal-binding.md`, especially §§2--4
  (the binding contract and its two explicitly open decisions).
- Vuoro tracker item #2312, reconciliation event 7158 (2026-12-15).
- Sprintctl `authority.py` and `work_application.py` at `origin/main`:
  served calls deliberately have no `authority_repo_uuid` registry and persist
  work by display `repo_id`.
- Vuoro Cloud `repositories` schema, gateway, and assertion issuer at
  `origin/main`: signed claims carry `repo_ids`, not an issued UUID mapping.
