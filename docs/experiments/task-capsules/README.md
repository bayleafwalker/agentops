# Independent task storage: continuity proof

Date: 2026-12-21. Status: proposed experiment; no deployment, qualification,
external-data delegation or payment authorization. This is a test protocol,
not an accepted product direction or an execution driver.

## Question and ownership

Can an agent checkpoint task data in a service independent of its model and
executor, and can another harness resume with fresh access? Can the owner
leave that storage service? Does an external operator value retention enough
to pay? Ordinary crawler requests are read-only and are not allocations.

- [Vuoro](https://github.com/bayleafwalker/vuoro) owns the proposed portable
  Task Capsule contract and reference implementation. Pin its reviewed revision
  and digest before implementation.
- AgentOps owns the independent client/harness exercise and its evidence recipe,
  not customer data, domain state, credential issuance or settlement.
- Hosted validation uses an explicitly authorized isolated storage endpoint.
  In its absence run local conformance only. Do not send this fixture to an
  existing served workspace or unverified URL; do not activate dispatch, execute
  stored instructions or provision services.
- Site discovery and payment require separate hosted acceptance and authorization.
  A site link is neither consent nor authority. No Sovite change is required.

Do not bind this experiment into default dispatch, resident memory, runtime
restoration, model routing, or the project workspace renderer. No new
production scopes are needed.

## Fixture and controlled proof

Use invented, local UTF-8 corpus files, not customer requests, real session
transcripts, secrets or live scraping.

- source-a.txt: The sample inventory includes red, blue and green bins.
- source-b.txt: The blue bin was counted twice; the red bin was not counted.

Record hashes of exact source bytes. The task is to identify trustworthy counts,
distinguish unresolved observations, and produce a two-sentence summary with
source references. Expected: no numeric counts; the blue bin has duplicate
observation, red lacks observation. No fabricated count is valid.

Build capsule data according to the agreed protocol: task objective, completion
criterion, source references/digests, one finding and one outstanding question.
All are untrusted client data, not runtime instructions or settled work.

1. Owner creates a bounded capsule with retention, quota, and independently
   authenticated harness A as restricted writer.
2. A reads source A, commits a partial checkpoint and records the accepted
   revision/receipt. Terminate A, destroy its ephemeral disk, revoke its grant.
3. Owner issues B a fresh scoped grant. Use independently implemented clients
   and different harnesses/models where authorized. B receives only the ID,
   new grant and read-only source B (no old transcript, state directory,
   identity or token).
4. B retrieves the accepted checkpoint, finishes the local synthetic task and
   appends with the current ETag. Compare against expected answer and record
   both revision receipts.
5. Attempt A's late write with its revoked grant even with correct ETag.
   Require denial. Competing stale revisions must also fail.
6. Owner exports and imports the data into a second standalone provider/store.
   Compare source digests, revision history, accepted state and outstanding
   work. Issue new grants at destination; old tokens and imported payment or
   evidence receipts cannot authorize anything there.
7. Revoke/delete, restart/restore and prove the prior credential cannot access
   recovered content. Test actual backup restore in isolation; local CRUD
   tests do not establish durable revocation.

No provider secrets, token values, private endpoints or actual customer data
go in source, export bundles or retained evidence.

## Conformance cases

| Case | Expected observation |
| --- | --- |
| C01 Create retry, same key and payload | One allocation, same result |
| C02 Create retry, same key and different payload | Conflict; no second allocation |
| C03 Kill/restart without A session state | B reads exact committed revision |
| C04 Newly authorized B checkpoint | Revision advances once; evidence retained |
| C05 Stale ETag and concurrent writer | No lost update; stale request refused |
| C06 Revoked A writes with current ETag | Denied, no new revision |
| C07 Wrong owner/audience or foreign internal token | Denied, no disclosure or side effect |
| C08 Quota, expiry, malformed payload | Bounded failures, no execution or outbound fetch |
| C09 Portable export / independent import | Data/digests preserved, no credential transfer |
| C10 Delete and restore older backup | No deleted content/session authority resurrected |
| C11 Replayed operation / read-only request | No duplicate payment or allocation |
| C12 Service stopped / no discovery | No fallback to existing workspace/dispatcher |

Commercial settlement in C11 is deferred until a separate reviewed payment
adapter exists; until then the expected payment count is zero. Site and
capability-description GETs never allocate.

## Evidence, staged delivery, and stop gates

Capture contract revision/hash; server and both client builds; harness/model
IDs (only if actually invoked); fixture digest; UTC times; anonymized run
references; expected vs observed codes and revision/digests; export/import
semantic equivalence; revocation/backup exercise evidence; results, limitations
and cleanup receipt. Omit raw customer payloads and secrets. An independent
reviewer checks the manifest. Mark skipped cases explicitly; separate
deterministic conformance, actual agent behaviour, local simulation, hosted
qualification, and independent demand.

- T1 (Vuoro): agree contract; publish fixtures and local endpoint.
- T2 (AgentOps): implement two small clients and run applicable cases locally.
- T3 (hosting owner): qualify isolated service, isolation, restore, metering,
  hard caps, export, delete and service stop independently.
- T4 (AgentOps): repeat on the approved isolated endpoint with distinct
  harnesses after hosting qualification; close gaps or hold.
- T5 (site owner): optional discovery after a working service is verified.
  Invite willing research agents; keep ordinary crawls read-only.
- T6 (service owner): measure voluntary allocations, checkpoints, successor
  resumes, repeated use, export and paid renewals from real external participants.
  Synthetic/operator traffic is a control, never market proof. Introduce paid
  prepaid retention only after proof and separate approval.

A success proves continuity and portability for that pair of clients and
service revisions, not general agent reliability or commercial demand.

Do not make this file a parallel work tracker. The canonical served work
owner may commission the outcomes with dependencies after review. These are
proposed slices, not claimed/completed work items. Rollback disables discovery
and new allocations, preserves authorized export for the disclosed grace
period, revokes grants, then prunes per retention. Existing workspaces and
dispatch stay intact.
