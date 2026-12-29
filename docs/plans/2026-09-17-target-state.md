# Target state: agent tooling and dispatch estate (2026-09-17)

## 26 December 2026 sourcing amendment

The [alternatives decision](../decisions/2026-12-26-execution-alternatives.md) takes precedence
over earlier build and comparison goals. Preserve the whole design. Lanectl
routes and reserves expiring capacity. Sovite admits requests to permitted
execution providers and enforces private placement even on failure. Target
a thin Kubernetes pod adapter. Keep work and evidence independent of runtime
loss and recheck effect authority at the resource owner. Older tripwires
prompt reconsideration only. No provider trials are scheduled.

**This is a target-state record, not a description of current behaviour.** Every claim
below is where the estate is meant to end up. Current behaviour lives in `AGENTS.md`,
runbooks and specs.

**Why this file exists.** The accepted end state for Vuoro and the agent tooling around it
is the far-future walk, adopted as owner decision D1 on 2026-09-14 under delegation. It
lives only in unversioned artifacts:
- `/projects/dev/_artifacts/agentops/session-notes/2026-09-12-vuoro-planning/DOSSIER-far-future-architecture.md`
  (§3 end state, §5 ownership, §11 critical path S0-S8, §13 kills, §15 triggers);
- `/projects/dev/_artifacts/agentops/session-notes/2026-09-14-owner-decisions.md` (D1-D4).

S2 item 6 then deleted tooling using "no outside consumer", which is not the criterion. The
operator directive (relayed 2026-09-17 by the S2 coordinator session) is that deployment,
deprecation and retirement follow from the goal state. This file carries the part of the goal
state that decides the agent tooling, in a repository.

**Status vocabulary:**
- `accepted-delegated`: adopted under the owner's 2026-09-14 delegation, with the source cited.
- `proposed`: derived by the oracle session on 2026-09-17 and not yet accepted.
- `accepted-operator`: taken directly by the operator on the date cited, outside the
  2026-09-14 delegation.
- `superseded`: replaced, with the successor named.

**MI-1 delivery amendment (2026-10-09):** the operator retired the original
GitHub Agentic Workflows comparison requirement. P1–P4 and the real different-harness
Track B case have bounded served acceptance evidence; see
[the delivered proof](../evidence/2026-10-09-mi1-bindery/README.md). The Track A
comparison text and tripwire below are retained as historical, retired for MI-1;
no vendor comparison or kill-rule outcome is established. This delivery record
does not change the status vocabulary or broaden proposed claims into an estate,
hardware or legacy-import qualification.

## Product direction amendment 2026-10-15

Status: **accepted-operator product direction**. The owner supplied an adjusted
[Vuoro product direction](https://github.com/bayleafwalker/vuoro/blob/main/docs/direction/2026-10-15-product-direction.md)
and requested assessment and landing on 2026-10-15. It defines a distribution of
shipped products plus four portable contract domains: work identity, evidence,
authority/delegation and learning from accepted outcomes. Its sourcing ledger
records provision, provision with adapter, build and defer decisions; none is an
implementation or deployment receipt.

This amendment has the following scope over the earlier target and dispositions:

- **TS-1 and TS-2:** native runtimes retain execution and model selection.
  Sprintctl is the reference work provider; the portable work contract can be
  served by a replacement provider after a documented swap. ActionQ's harvested
  invariants remain useful; its retired runner, queue and daemon do not return.
- **TS-3 and TS-7:** recipe/profile revision references and ExperimentRecord
  return to product scope for comparisons across providers and accepted outcomes.
  This supersedes the earlier exclusion of those learning records. Observed
  instruction/skill digests stay observed; compiled profiles, instruction locks,
  runtime policy compilers and a Vuoro model router remain out of scope.
- **TS-5 and TS-6:** protected acceptance remains digest-bound and EvidenceSet
  remains derived from authoritative records. There is no new auditctl evidence
  home, parallel acceptance writer or change to preservation of historical shards.
- **TS-15 and TS-18:** telemetry is provisioned; adapters version their mappings
  and reference available observations. A backend swap cannot promote evidence
  assurance or turn a provider completion event into work acceptance.
- **TS-16:** public coordination and customer-controlled protected authority stay
  separate. The protected side may pull proposals; the public side gains no
  inbound effect path, credentials or effect-apply scope. New multi-tenant and
  cross-organization expansion is deferred, not removed from running systems.
- **TS-19 and TS-20:** existing correctness/authority conformance stays useful.
  A supplier-independence claim additionally requires a dated row-specific swap.
  Coverage baselines retain observation windows, strata and denominators; the
  historical MI-1 samples are not a current estate measurement.

The direction reopens product learning scope without reviving the retired
implementations or relabeling component status. Its open decisions remain open;
runtime, schema, deployment and protected-authority changes require their own
owner implementation work and evidence. Earlier claims and their source history
are retained below with this scoped successor.

## Operator ruling amendment 2026-11-07

Status: **accepted-operator**. On 2026-11-07 the operator rejected a goal-state
plan because it "over-weighted retiring and not building tools on the basis of
usage notes, which is not the relevant reason for this ecosystem"
([archived rejected plan](archive/2026-11-07-rejected-opus-goal-state-plan.md)).
This restates the 2026-09-22 direction recorded under the E1 tripwire below
("Plans should always aim for assumption of use"). Under the intent-first rule,
the claims that conflict with it are corrected here, not applied:

- **TS-12:** producers are still measured before a contract is added or
  retired. The clause "machinery with zero outcomes for six months is deleted"
  is **superseded**. Low usage or dormancy is not a reason to retire, archive
  or delete a tool or repository. Such tools are recorded in the
  [plan register](REGISTER.md) and the [decision index](../decisions/INDEX.md)
  with owner, purpose and status `held/dormant`, as facts.
- **Tripwire "Six months with zero hits from a restored interim tool. Delete it":**
  **superseded** on the same basis.
- Retirement follows only from an accepted decision that names the retired
  thing and its successor (for example kctl under estate plan EE-07, hybrid
  dispatch under S2 item 6).

## Decision feedback amendment 2026-11-09

Status: **accepted-operator planning direction**. The operator requested landing
the revised [decision-record and lane-feedback direction](https://github.com/bayleafwalker/vuoro/blob/main/docs/plans/2026-11-09-decision-records-and-lane-feedback.md).
This supersedes only E4's blanket instruction that predictive or headroom
balancing "must not be built toward". Source-qualified allocation belongs to
[lanectl's existing capacity loop](https://github.com/bayleafwalker/lanectl/blob/main/docs/plans/2026-11-09-decision-records-and-capacity-feedback.md),
with provider/account pool identity, units, freshness, applicable refresh
windows, in-flight reservations and outside-lane consumption made explicit.
Configured budgets and CLI usage totals do not establish subscription
entitlement or a supported provider quota API. Missing or stale inputs retain
the previously authorized static/reactive policy; placeholders grant no burn
capacity and observed exhaustion supplies no
cross-provider switching permission.

TS-1/TS-2 still keep execution and model choice outside Vuoro. AgentOps records
native requested/observed bindings and closeout evidence; lanectl owns lane
allocation and admission; Vuoro supplies portable record semantics and derived
reads. Preserve the historical E4 observation below without treating it as a
current provider inventory. Proposed record fields and interfaces require owner
implementation; this amendment qualifies no runtime behavior or learned router.

## Target claims

| id | Claim | Status | Source |
|---|---|---|---|
| TS-1 | Vuoro owns release, evidence and decision semantics inside sprintctl's served authority. It is not a runner, queue, model router or worker supervisor. TS-16 does not change this, and the two E steps that look closest to it are reconciled here rather than left to a reader. **E3 is not a queue.** An `EffectIntent` is a record of a proposed change that a single homelab-side consumer polls and executes — the same shape as a commit Flux reconciles. Vuoro stores it, serves it on read, and does nothing else: Vuoro never assigns, schedules, retries, supervises or expires an intent — any one of those five verbs voids this resolution. That is strictly less queue-like than `claim_work`, which TS-1 already permits, because no lease and no dispatch attach to an intent at all. If any of assignment, scheduling, retry, supervision or expiry is ever added, the exclusion bites and the added behaviour belongs outside Vuoro. **E4 does not route.** On a rate-limit denial Vuoro records the `rate_limit_event` as evidence, releases the lease, parks the claim, and records which model family a subsequent attempt used. Choosing the next family is the harness's or the dispatcher's act; the substrate observes the choice and never makes it. | accepted-delegated | owner-decisions D1; dossier §3, §5; E3 not-a-queue reading session-asserted 2026-09-20, reversible; E4 does-not-route reading session-asserted 2026-09-20, reversible |
| TS-2 | Execution, sandboxing and model choice stay native to the harness (Claude Code, Codex, OpenCode) and are excluded from Vuoro and agentops. Vuoro records only the observed profile digest. TS-16 does not change this: the published surface carries read, coordinate, record and propose, and no execution. Nor does E4 change the model-choice half: the substrate records a family denial and parks the claim, and the harness or the dispatcher picks what runs next. Vuoro records which family a subsequent attempt used; it does not select it. | accepted-delegated | dossier §5 Externalizes "EXCLUDE"; §13 kills PLAN T8 (both dispatch paths retire) |
| TS-3 | Role and skills are observed, not compiled: instruction and skill digests are recorded at session start (S6). No compiled profile, skill lock or role preset. | accepted-delegated | dossier §3 table "observed profile digest", §5 "instruction digests are observed, not compiled", §11 S6 |
| TS-4 | Two harness hooks carry Vuoro semantics: session start (binding plus profile digest) and stop (cost snapshot). Local guard hooks (sandbox, NFS, bounded read, forge credential) stay as operator enforcement. All hooks live outside `templates/dispatch`. | accepted-delegated (Vuoro hooks); proposed (guard hooks) | dossier §5 Owns, §10 L2 |
| TS-5 | Accept, reject, withdraw, supersede and revise are one Decision object, bound to a Release digest and evidence digests. It is the only writer of terminal status (S3). No parallel acceptance records. | accepted-delegated | dossier §4 Decision row; §11 S3 |
| TS-6 | Evidence is append-only, converging on one home at S4. New hosted-runtime captures are authoritative in the substrate hash chain; repository exports are projections (agentops#2480, Decision 199, 2026-10-03). Existing committed auditctl shards remain authoritative historical source records until verified S4 import and must not be rewritten. Import preserves authored payloads, original digests and provenance alongside the chain/import reference; an envelope does not replace an original digest. These are target semantics, not a claim of deployed hosted reachability: until TS-16's record path exists, hosted evidence is absent rather than late. | accepted-delegated (S4 home and shard preservation; hosted authority under the coordinator delegation) | dossier §8 Migration row ("auditctl authored rows keep their digests"), §10 L1.4, §11 S4; agentops#2480 Decision 199 (2026-10-03) |
| TS-7 | Cost per release and profile comparison are derived queries: the newest cumulative snapshot per session, joined through the binding. No settlement writer, no hand deduplication. | accepted-delegated | dossier §4 Derived, §7 capabilities 8-9, §11 S6 |
| TS-8 | Continuation works across session, host, model and harness through a handoff checkpoint: handoff/v1 files now, ledger evidence from S6. Harnesses without SessionStart (Codex) need an explicit launch path. TS-16's surface is a second route to the same property, not a replacement: a hosted session that can read, claim and record continues from the ledger directly, while the checkpoint stays the route for runtimes that cannot reach a surface at all. | accepted-delegated (checkpoint); proposed (Codex launch path, since Codex is live: 71 sessions 2026-09-01..15) | dossier §8 Recovery row, §11 S6 |
| TS-9 | Resumability and successor export are proven by rehearsal (S8), not asserted. The rehearsal covers runs that can reach the evidence home; a hosted run cannot, so until TS-16's paths exist S8 proves the property for perimeter runs only and must not be read as covering the estate. | accepted-delegated | dossier §10 L1.7, §11 S8; direction §13 falsifier 1 |
| TS-10 | Legacy direct-DSN writers are fenced by mechanism at S5. Until then the fence is a check that no shared profile or `.envrc` selects a direct PostgreSQL backend. Both rest on writers being able to reach an internal database, which is the assumption TS-16 attacks: revoking the DSN does not give a hosted writer a write path, and does not remove the need for one. | accepted-delegated (S5); proposed (interim check) | dossier §9 "Legacy writers unfenced", §11 S5 |
| TS-11 | Dispatch manifests are not an authority (0 manifests as authority). `review_required` becomes the Release acceptance-contract default. Manifests and their schema retire once S3 contracts and S6 digests replace their remaining inputs (skill selection, verification routes). | accepted-delegated (end); proposed (retirement point) | dossier §5 Absorbs, §6.3 |
| TS-12 | Declared contracts are measured for producers before a new one is added and before one is retired. Machinery with zero outcomes for six months is deleted. | accepted-delegated (trigger 7); proposed (producer instrument until S5 catalog queries) | dossier §15 trigger 7; direction §13 falsifier 11; `/projects/dev/AGENTS.md` measure-before-declaring |
| TS-13 | Metanarrative claims and observations and published kctl entries become Evidence kinds (claim, lesson, observation) at S4, after the audit history import. Each keeps its source digest, original status and date. Unpublished candidates stay where they are, and nothing becomes a Decision. No old store is deleted by the move. `agentops metanarrative` stays until then. | proposed | dossier §5 Absorbs (kctl data as lesson evidence), §11 S4 |
| TS-14 | Project-instance folders (`_projects/*`) are derived work folders, never a store. `materialize_project.py` stays keep-narrow until S6 ledger checkpoints cover cross-host resume, then gets re-decided against trigger 7. | proposed | dossier §6.3 (local stores 7 to 3), §8 Recovery row; disposition-register `project-instance-runtime-envelope` |
| TS-15 | Native harness telemetry is emit-only observation (OTel to Langfuse under the accepted harness-evidence policy). Its attribute allowlist must exist and be checked in CI before the exporter is enabled. | accepted-delegated (policy 2026-09-14) | `agentops/docs/architecture/harness-evidence-policy.md:3,196-210`; dossier §5 telemetry DEPEND emit-only |
| TS-16 | The record covers automated activity wherever it runs, not only inside the perimeter. The control question is what proportion of automated activity is reconstructable; for hosted runtimes today it is zero. Two reachability paths are in the target state: a narrow **public** MCP surface for interactive runtimes (Cowork, claude.ai, mobile, Routines, cloud sessions, OpenAI Responses), and the Managed Agents self-hosted worker for unattended runs. The boundary is binding: intent, coordination and evidence may cross to a runtime the operator does not host; effects and credentials may not. Every tool on the published surface classifies as read, coordinate, record or propose, and there is deliberately no effect-apply scope — that absence is a design decision, written down here so a later session does not helpfully add one. A hosted runtime's maximum achievable outcome is an unmergeable branch and a queued intent: the homelab-side reconciler signs, not the cloud session, so the property obtained is a verifiable chain from a signed commit back to a run record naming runtime, model and profile revision. That is recorded and reconstructable, **not** attested, and must not be described as attestation. | accepted-operator (both paths, public surface first; boundary; no effect-apply scope); proposed (tool set, auth mode, E0-E4 shape) | operator DECISION 1, 2026-09-20; edge doc §3 boundary, §5 EffectGrant scope, §7 signing, §8 worker option |
| TS-17 | An accepted result is reconstructible from one derived read: released intent and revision, attempts and claims, exact artifact digest, verification evidence, accepting identity or policy revision, effect receipt, and every missing link named explicitly as missing. The reading surface is operator-projection over owner records. It is not a store, not a second acceptance path, and not another activity timeline. | proposed | vuoro `docs/plans/2026-10-05-market-integration-milestone.md` §6 P1 |
| TS-18 | Provider evaluation and event results (Claude outcome verdicts; GitHub workflow, PR and check results) are imported as Evidence with provider and build, session reference, artifact digest, rubric or check revision, observed instruction digest and assurance level; anything not supplied is recorded `unknown`. A provider verdict is an input to a Decision and never the Decision: it cannot satisfy acceptance for an artifact whose digest is not the release's current one. Provider session IDs are references and never work identity. Integrations are additive and removable without moving authority or rewriting history. TS-3 and TS-15 are unchanged: no compiled profile, no evaluation backend. | proposed | milestone plan §6 P2, §2 |
| TS-19 | The authority-plane abstraction ActionQ carried is held as a provider-neutral conformance suite in Vuoro (exact-digest acceptance, revision conflicts, replay and idempotency, stale claims, public/protected-boundary refusals) and stays independent of any provider's storage layout. Implementations conform at their respective horizons. Lease/claim stays outside the frozen federation contract (register `actionq`). | proposed | milestone plan §6 P3; register `actionq` goal_state.amended (2026-09-30) |
| TS-20 | The proportion of relevant runs and effects that can be reconstructed is measured, by failure class (capture failure, unattributed work, inaccessible artifact, missing receipt), with the sample size stated beside every percentage. This is TS-16's control question made measurable; TS-12's measure-before-declaring applies. | proposed | milestone plan §6 P4 |

**TS-16's source, and its dependency risk.** The edge doc is `Vuoro at the Edge` (2026-09-19). It
landed as `vuoro docs/plans/2026-09-20-vuoro-at-the-edge.md` (merge c4740f6b); a reader who needs
it can open that file. Its E0-E4 sequence depends on phases of *the first-principles rebuild*
(Phase 0-6, ADR-02, ADR-05), which landed as
`vuoro docs/plans/2026-09-19-agentic-pipeline-first-principles-rebuild.md` — a reader can cite and
open it. That dependency is discharged as of 2026-09-20; no E step is blocked on it being recorded
any longer. The rebuild's `##` sections are numbered 1-18 (vuoro PR #108), the numbering its own prose already used, so §15 cites literally: §15 Reconciliation, whose vuoro.cloud row carries the verdict. Not §14 Build-vs-buy ledger, which is keyed by plane and has no vuoro.cloud row. The edge doc reverses the
verdict recorded in the vuoro.cloud row of the rebuild's §15 Reconciliation table, which reads
"Revisit. superseded — see the companion doc Vuoro at the Edge", together with its open question
"Does vuoro.cloud stay up?" The verdict being reversed was "park" (vuoro.cloud serves no user);
it is reversed on the ground that the hosted variant serves runtimes the operator does not host
rather than external users.

**Hosted evidence authority — resolved 2026-10-03 (agentops#2480, Decision 199).**
New hosted evidence is authoritative in the substrate hash chain, and repository exports are
projections. E2/#2466 `append_evidence` must commit to the authenticated append-only chain and return
its evidence identity/digest; projection is not a second acceptance step. S4/#2485 must preserve
legacy authored shard payloads, original digests and provenance through verified import (TS-6).
This resolves the authority direction left open in the direction document's §0.2/§14; it does not
prove implementation, verified import, hosted reachability or reconstructability. TS-16 grants
no hosted merge rights, signing authority, credentials or effect-apply scope.

**A concrete TS-16 gap and its fix (agentops#2471, 2026-09-20).** A read-only Routine
(claude.ai cloud session on a schedule) produced verdicts that existed only in its cloud
transcript — no PR, issue or comment anywhere the perimeter could read, indistinguishable
from the routine never having fired. Practical guidance for avoiding this in any cloud
routine now lives in
[`../runbooks/cloud-routine-authoring.md`](../runbooks/cloud-routine-authoring.md): a
routine whose output is a judgement must end by opening a GitHub PR carrying it (the
sanctioned crossing this row's boundary describes), never by being handed a forge or
served credential.

## Path (agent-tooling moves only)

**W39–W41 adoption intake (2026-10-11):**
[the bounded ecosystem plan](2026-10-11-agent-systems-w39-w41.md) develops
session-independent work identity, advisory routing measurement, containment
qualification, skill provenance and upgrade denial tests. It also records
A2A-first evaluation at independent agent-service boundaries and refines
existing Cloud onboarding work. These are proposed investigations and review
rules; they change no target-claim status, execution ownership or deployment
authority. The report's Agents SDK freeze claim was not established by the
official pages checked; no migration depends on it.

1. **Now (S2 remainder).**
   - Restore the tools whose target role is live: TS-6, TS-8, TS-10, TS-12, TS-15, and the schemas that kept producers still reference.
   - PR-B deletes `templates/dispatch/hooks`, including `lifecycle-adapters.v1.json`.
2. **S3.** Decision and Release land. The sprintctl capability-receipt record types are folded
   into Decision and legacy evidence in the same migration.
3. **S4.** One evidence home. Retire the append-only shard check, session mechanization,
   kctl and the metanarrative stores.
4. **S5.** DSN revocation. Retire the interim DSN check and the producer instrument, which
   becomes a catalog query.
5. **S6.** Session binding records instruction and skill digests; cost and profile queries
   are derived; ledger handoff checkpoints replace handoff/v1 files. Retire dispatch manifests,
   their schema and `sync_skills.py`.
6. **S8.** Rehearsed export and import, reusing the resume probe's scenario.
7. **E0-E4 (reachability, TS-16).** Runs alongside S3-S8, not after it. Each step names the
   rebuild phases it depends on; those phases are recorded in
   `vuoro docs/plans/2026-09-19-agentic-pipeline-first-principles-rebuild.md` (see above), so no
   E step is blocked on them any longer.
   - **E0.** Harden before exposing anything: evidence chaining, lease expiry with heartbeat,
     rate limiting, endpoint monitoring. *Depends on rebuild Phase 0 and 2.*
   - **E1.** Read-only surface (`list_ready_work`, `describe_work`), ~~one static bearer~~
     **OAuth 2.1** (short-lived, audience-bound, workspace-scoped tokens), dual-era protocol
     support. ~~A day of work, and reversible by deleting the connector.~~ Dual-era support
     is kept because the client protocol-version matrix is third-party and dated July 2026;
     re-check it before dropping `initialize`. Scheduled-task connector bugs have no vendor fix
     confirmation, so Routines is not assumed to work. *Depends on E0* — nothing is
     exposed before the hardening lands.

     **Revised 2026-09-22.** The static bearer is superseded (supersedes the acceptance of
     agentops#2470): it has no expiry, no revocation semantics, no client identity, and is
     replayable against the surface if stolen. The claude.ai connector dialog supports all three
     OAuth client paths, so the client side is not the obstacle. The estate has no MCP
     authorization server and no protected-resource metadata endpoint today, so this is a real
     build and no longer "a day of work" — scope it before committing to a date. "Reversible by
     deleting the connector" is struck for the same reason the month-long tripwire is: it is a
     disposal-shaped justification, and the operator has directed that plans assume use.
   - **E2.** Claims and evidence: `claim_work`, `heartbeat`, `append_evidence`,
     `write_session_note`, `complete_work`, with lease handles, idempotency throughout and
     `(handle, auth_context)` validated per call. *Depends on E0 and rebuild Phase 1.*
   - **E3.** `propose_effect` plus the homelab reconciler, diff-shaped intents only.
     *Depends on E2.*
   - **E4.** Reactive quota failover, recording only: `rate_limit_event` as evidence, and on
     a denial release the lease, park the claim, and record which model family a subsequent
     attempt used. Choosing the next family is the harness's or the dispatcher's act, not the
     substrate's — TS-1 excludes model routing and TS-2 keeps model choice native to the
     harness. The value is that a lost afternoon becomes an event in the record.
     **Historical 2026-09-17 source assessment; its no-build inference is
     superseded by the 2026-11-09 decision feedback amendment above.**
     There is no supported programmatic read of plan consumption on either vendor, so
     predictive or headroom balancing — "send this to whichever pool has headroom" — is not
     buildable and must not be built toward; "quota failover" here means reaction to an
     observed denial, never balancing. *Depends on E2 and rebuild Phase 3 and 6.*
   - No step adds runtimes for coverage. Codex cloud's lack of MCP support is inferred from
     documentation silence rather than stated, so it is not planned for; if it changes, E1's
     surface works unmodified.

8. **MI-1 (market integration milestone).** Runs alongside S3-S8 and E0-E4 and adds no
   execution driver. Track A compares the native-harness workflow with GitHub Agentic
   Workflows on suitable GitHub repositories (operator minutes, accepted-result quality,
   recovery effort, cost). Track B runs a hosted session, a different native harness
   continuing from durable records, a protected verifier on the exact artifact, and a
   receipt chain, with one interruption and one stale proposal. Acceptance: the successor
   continues without the predecessor's private conversation; a stale or changed artifact
   cannot reuse approval; another reader can explain why the effect was authorized. TS-17
   to TS-20 are its deliverables. Detail: vuoro
   `docs/plans/2026-10-05-market-integration-milestone.md`.

## Tripwires (evidence that this target is wrong)

- **Increment 0 re-run at 18 or more of 20 answerable.** The kernel is unnecessary and S3-S8
  do not run; tooling kept "until S6" must be re-decided on its own evidence (dossier §15
  trigger 1).
- **Observed digests can't distinguish outcomes after S6.** If profile comparison (capability 8)
  can't separate first-pass acceptance by observed profile digest over a quarter, then "observed,
  not compiled" (TS-3) is wrong, and compiled profiles (AgentProfileRevision, skill lock) come back
  into scope.
- **Sustained concurrency above 5 workers,** or harness-native subagents failing the maintenance
  lane's cost per accepted item. TS-2 is wrong for bulk work; durable execution by DEPEND is the
  preserved option (dossier §15). Do not revive hybrid dispatch.
- **A Codex or OpenCode session can't continue a Claude handoff (or the reverse) from the
  checkpoint alone.** TS-8 is unmet.
- **Six months with zero hits from a restored interim tool.** Delete it (trigger 7 applied to
  this file).
- ~~**A month of E1 without the substrate being reached from a hosted runtime.** The need TS-16
  claims is not there; E2-E4 are not built, and the read surface is deleted rather than kept
  warm (edge doc §9 stop condition).~~ **SUPERSEDED 2026-09-22 by operator direction:** "Building
  in deprecation at this point is excessively wasteful. Plans should always aim for assumption of
  use." The month-long clock is demoted to at most a post-launch prioritisation review, and it
  must not shape the deployment, the telemetry or the auth design. Struck through rather than
  deleted because the reasoning is still the honest record of what was believed on 2026-09-17,
  and because a tripwire that simply vanishes reads as one that was met.

  What replaces it is a tripwire on the same underlying question — is the need real? — that does
  not build a deletion into the design: **E1 in use with no E2-E4 follow-on, and no session that
  produced a reconstructable record.** A read-only surface moves TS-16's control metric (what
  proportion of automated activity is reconstructable) by exactly zero on its own; its whole value
  is the foundation it lays. If the foundation is laid and nothing is ever built on it, TS-16's
  claimed need was not there — but the response is to stop investing, not to delete a working
  capability. Ordinary GitOps rollback is sufficient reversibility.
- **A concrete case within six months that genuinely requires an effect-apply scope.** Then the
  "name the imperative class explicitly" clause was hiding a real gap rather than an empty one,
  and TS-16's boundary needs re-deciding rather than reasserting.
- **Track A of MI-1 shows GitHub Agentic Workflows matching or beating the native path on
  operator minutes, accepted-result quality, recovery effort and cost for GitHub-contained
  work.** Record the decision to use it and build no further dispatch machinery for that
  work. Vuoro's claim then rests on Track B and the cross-boundary cases.
- **A reader cannot explain why an accepted effect was authorized from the TS-17 view
  alone.** The record is insufficient; fix capture (TS-16 E2 onward) before building more
  views.
