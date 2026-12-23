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

## Candidate offline portability proof (2026-12-21)

The local reference contract is the proposed v1 profile recorded in
[Vuoro's merged proposal](https://github.com/bayleafwalker/vuoro/blob/d73abb0e69cf550ff6716afefd08b00134534455/docs/plans/2026-12-21-independent-task-storage.md).
This slice tests the local data transfer portion of T2 / C09. It does not
commission work or qualify hosted operation, agent behavior or payment.

`portable-capsule.mjs` is a separate, standard-library Node 24 implementation,
without Vuoro source imports or network calls. It verifies the complete export
manifest, explicit coverage, identities, exact checkpoint bytes, byte lengths,
SHA-256 chain, revision order, receipts, timestamps, strict JSON and size bounds.
A complete history is required; corruption, unknown profiles, stale/conflicting
local imports and unexpected envelope fields fail closed. Unknown checkpoint
fields, including claims about a task, remain inert caller-provided data. Exact
field validation of the envelope rules out embedded grant/identity credentials
there; validation cannot establish that arbitrary checkpoint text contains no
sensitive values, nor that assertions or receipts are truthful. A digest only
proves consistency with the bytes or trusted reference against which it was
checked; a malicious sender can recompute an entire manifest.

The local import uses a fresh storage incarnation ID and installs a complete
record by a no-overwrite hard link in a trusted, operator-owned filesystem.
Replaying a semantically identical export is idempotent; different histories or
source incarnations using the same logical ID are rejected rather than silently
merged. The store has no grant or token table. File-level access is the OS user's
responsibility, not a new task authorization system. Complete-file installation
is process-atomic with ordinary filesystem semantics; it is not a power-loss,
backup/restore, revocation, retention or multi-tenant qualification. There is
no runtime or default dispatch binding.

Run from this directory (no package install, network, or provider credentials):

~~~sh
node --test portable-capsule.test.mjs
node portable-capsule.mjs verify fixtures/python-reference-export-v1.json
~~~

The tests exercise an independently constructed synthetic export as well as a
captured export from the Python SQLite reference candidate
(`vuoro/tests/experiments/task_capsules/fixture-export-v1.json`). The latter is
copied here byte-for-byte, SHA-256
`b497a08de66fc3278d1cd475483c63057526238f2d15fc581e5ef57f23619738`.
The candidate's fixture creates two revisions using a synthetic clock and
local identities; these are not observed customer operations. With Node
v24.24.0, all 43 local tests passed, including importing this capture into a
fresh incarnation, removing the input export copy and recovering each stored
checkpoint from a separate Node process:

| Revision | Exact bytes | SHA-256 of exact bytes |
| --- | ---: | --- |
| 1 | 224 | `62b476f8222a0eed3337b103f308292a5dab8fb8902ed55ed4b1f981b93b8c77` |
| 2 | 233 | `2bd1f2dc6e3e595fa725289a45bb12669f866e3ae043eea00c2195d58a17f052` |

Other negative tests include corrupt rehashed JSON, duplicate keys/receipts,
noncanonical encodings, unsupported schema, incomplete or divergent histories,
quota/bounds, absent checkpoints and corruption of a local import. This result
establishes data interoperability for the tested capture and local reader only;
no distinct live agent models, host isolation, service credentials, payment,
old-authority refusal after backup restore or external demand were exercised.
T2's full cross-harness exercise and T3–T6 remain open and gated.

## Local continuation across Codex and Claude Code (2026-12-21)

`run-continuity.py` stages the invented inventory task with the Vuoro SQLite
reference and the independent Node importer. The trusted local driver owns the
database and grants. It passes only synthetic source A to Codex, commits the
validated partial observation, waits for Codex to exit, removes its scratch
directory and revokes its write grant. The driver reopens SQLite and uses a
fresh successor grant to retrieve the exact committed bytes. Claude Code runs
in a fresh scratch directory and receives that checkpoint and source B in its
prompt. The model processes receive neither capsule credentials nor copies of
each other's session state. Both native calls disable execution tools and
session persistence.

From the AgentOps root, with Python 3 and Node 24 on `PATH`, provide a Vuoro
checkout containing [the merged reference implementation](https://github.com/bayleafwalker/vuoro/commit/d2288109d87705363a43cfb35af2fd0ca26f7042).

```sh
python docs/experiments/task-capsules/run-continuity.py /path/to/vuoro
```

The default run uses deterministic local responses. With both native CLIs
installed and signed in, add `--mode native` to test actual continuation. That
mode makes one request per provider using only the invented fixture and its
checkpoint. A timeout or rejected result fails the run. Both modes print a
summary with file digests, revision receipts, oracle results and cleanup state.

The [recorded native run](fixtures/native-continuity-evidence-2026-12-21.json)
used Codex CLI 0.178.0 requesting `gpt-6-luna`, then Claude Code 2.1.353 requesting
`claude-sonnet-5-5`, with Node 24.22.3 verifying import. In one completed handoff,
Claude reported no trustworthy counts, a duplicate observation for blue, a
missing observation for red and an unresolved count for green. The reference
refused the revoked credential even at the current ETag and rejected the stale
ETag under current authority. The independent importer recovered both revisions
byte for byte after the temporary export file was removed. All local scratch
stores were removed.

This records the local harness substitution result for C03, C04, C06 and C09
and the stale-ETag part of C05. It uses a single trusted driver as the client
boundary. Hosted authentication and isolation, concurrent writers, and stale
backup recovery belong to the separate service qualification. The hosted
continuation gate T4, site discovery and demand measurement are still pending.
