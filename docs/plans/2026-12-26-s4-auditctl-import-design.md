---
doc_id: agentops-s4-auditctl-import-design
purpose: proposal
lifecycle: proposed
effective: 2026-12-26
applies_to:
  components: [auditctl, sprintctl]
subjects: [evidence-home]
---

# S4: moving auditctl history into the Sprintctl evidence schema

Status: **proposed**, 2026-12-26, for `agentops#2485` (AU-K01). Everything here is rehearsed on disposable databases
with invented records and with shards that are already public. Nothing has been
imported into a live service, and this note approves no import, cutover or soak.
Updated 2026-12-29 with the accepted source: the private audit archive.

## Direction

This note inherits its direction from TS-6 in the
[target state](2026-09-17-target-state.md) and Decision 199 on `agentops#2480`:
new hosted captures belong to the service's evidence chain, and committed auditctl
shards stay authoritative for history until a verified import. The
[execution decision](../decisions/2026-12-26-execution-alternatives.md) confirms
it: Sprintctl owns acceptance and settlement, evidence outlives every run, and late
submissions are kept with their provenance. It removes no part of the item. It does
keep the work small: scripts run by an operator, no service operation, no console.

## The source

An independent review on 29 December 2026 accepted the source scope for the audit
history import. The source is the private archive, which contains every committed
shard record unchanged. Records with an empty session and rows that survive only in
an index are imported as marked historical forms, never repaired. A trial on an
isolated database may follow once the import tool can read the archive. No live
import is approved.

This means that no shard is committed to a project repository for the import. The
reviews, manifests and receipts of the import are as private as the archive. This
replaces the source inventory in the
[preparation note](2026-10-03-s4-evidence-home-preparation.md).

## What moves and what stays

| Moves to `work_evidence` | Stays |
| --- | --- |
| Every record of the private archive once, as exact bytes | The archive and the shard files in Git, unchanged |
| Its original digests, owning name, archive commit, file and line | auditctl, its release line and its local capture |
| Surviving old index rows, with their typed values | The private index snapshots themselves |
| The digest of the review that lists gaps and class counts | The review file, with the private import receipts |

`work_evidence` is a separate PostgreSQL schema that Sprintctl owns, present since
schema version 36. The import adds no schema change. An imported record is history.
It never proves that something ran, settles work or claims a complete stream.

The derived-evaluation rules, including `effect_uncertain`, are in the
[preparation note](2026-10-03-s4-evidence-home-preparation.md) and do not change.

## Digests and provenance

- The raw line digest covers the exact bytes with the line ending. The payload and
  record digests are kept as auditctl wrote them. A missing one is recorded as
  `absent`. No digest is invented.
- The import adds a digest of the stored material and one link in the evidence chain.
  They have their own names and replace nothing.
- Every line gets one class: `current-valid`, `historical-incompatible` (an empty
  session, which auditctl now refuses), `legacy-no-position` (older than the
  envelope) or `unsupported`, which stops the import.
- A missing stream position stays missing. The review lists it, nothing is
  renumbered, and no filler record is made.

`scripts/s4_shard_compare.py` in Sprintctl shares no code with the importer. From
the archive, the review and the target it derives every row that should exist, and
compares all columns of every record. It fails if a record is missing, extra, different,
or also held by another import.

## Late and duplicate entries

- An exact copy of a line inside one source keeps its own place, under the same
  event identity.
- Two different lines with one event id stop the import.
- A repeated import returns the first receipts and writes nothing.
- The `approve` command refuses an event that another import already holds.
- Late lines are handled by a new freeze at a later commit. Undo the old import, then
  import the new freeze, which holds old and new lines. Nothing is lost in between,
  because the archive still has all of it. This was chosen over adding a second, partial
  import because it is the easiest to undo and to compare.
- History can never overwrite an accepted result or release dependent work: it has no
  claims, and the import writes only to a run of its own.

## Undoing a wrong import

Every step is one transaction, so an interruption leaves nothing behind.

`scripts/s4_shard_import.py undo` then removes one import completely: approval,
closure, records, receipts and chain items. `approve` prints a digest of the state
before it, and `undo --expect-state` commits only if exactly that state is back.
Other imports and ordinary work are untouched, and the same import can be made
again. `approve`, `import` and `undo` each have a dry run that does the real work and
rolls it back.

Limits:

- The storage refuses deletions, so only its owner can undo. The script suspends the
  guards inside its own transaction and checks the storage definition before it
  commits.
- It refuses while a row in Sprintctl's `work` schema names the import, one of its
  records or one of its events, because accepted evidence must not lose its
  reference. Rows that named an event before the import can be accepted by their
  count. References outside that schema are not found.
- It holds back every write to Sprintctl's work tables while it runs, so that no new
  reference can slip in. On a busy database it refuses and changes nothing.
- The empty import run stays as an ordinary row. It is registered before the
  approval.
- The database keeps no trace of an undone import. The printed results are kept with
  the import receipts.

A database backup from just before the import remains the second way back.

## Rehearsal result, 26 December

PostgreSQL 16, 41 shard files with 7,683 lines from four public repositories, one
manifest for each:

| Repository | Commit | Lines | Differences |
| --- | --- | ---: | ---: |
| agentops | `6297a9cd1eddc4f2b675991d7d669680bebcbfda` | 7,603 | 0 |
| scribectl | `0e9a08240246c57a3d1a89fb286733db693019c2` | 53 | 0 |
| auditctl | `ebe2bc9d8c33ea90e743ce6cab35baa94a1f62b1` | 21 | 0 |
| homelab-analytics | `bd05337e33731cd406ee4bf45a9b61695e5177f6` | 6 | 0 |

Repeating each import changed no row. Undoing all four, last one first, brought back
each earlier state exactly. No line there has a record digest: 7,619 payload digests
were verified and 64 are absent.

Tests with invented records cover interruption, late lines, index rows, a wrong
target and every stored column. Each new property was broken on purpose once, and a
test failed each time.

## The absorb test

The gate in the [preparation note](2026-10-03-s4-evidence-home-preparation.md) asks
that work done through an outage ends in the same effective state as the same work
done without one, derived results included, and that anything else is refused. The
[October proof](../evidence/2026-10-09-s4-causal-proof/README.md) covered offline
intake, replay and three refusals. It did not compare evaluations, let evidence
expire or an input change during the outage, crash the service, or leave an accepted
effect unresolved.

`scripts/s4-proof/s4_absorb_gate.py` adds those. It runs the released service image
and CLI against disposable databases, before the October checks:

- The same request bytes go through three histories: always online; killed before the
  first request and back after the evidence expired and an input changed; and killed
  after each of the four commits, before the reply.
- In each, one accepted effect is used by a harness that is then killed, and one is
  accepted with no use on record. Then a Decision accepts the item.
- Every row of the `work` schema is compared field by field, with the evaluation at
  seven fixed cases and the client's cursors. Only the fields listed in the script may
  differ: receipt times, and digests over those times or over generated ids. Each of
  those digests, event-chain links included, is recomputed from its content. A copied
  time must equal its source; any other must fall inside its history. The run then
  puts a false value into each listed field in turn and must find it.
- An altered request, a changed digest under a used key, a trailer naming an unknown
  Release, an item edited during the outage and a head taken by a concurrent writer
  must be refused or kept unlinked, without changing the owner's state.

```bash
scripts/s4-proof/prepare-env.sh NEW_DIRECTORY    # pinned releases, checked by digest
S4_PROOF_PYTHON=NEW_DIRECTORY/venv/bin/python S4_PROOF_PACKET_ROOT=RECEIPTS \
  timeout --foreground -k 30s 1200s scripts/s4-proof/s4-offline-causal-pg.sh
```

It needs Docker, OpenSSL, uv and PostgreSQL 16 or Nix, and takes about four minutes.
No workflow runs it: rerun it by hand when the proof or its pins change. The
[recorded result](../evidence/2026-12-26-s4-absorb-gate.json) has the versions, row
counts and receipt digests.

What a pass does not say:

- The evaluation answers `unknown` and `reconcile` for both unresolved effects and
  grants nothing, as the gate requires. It does not tell them apart and does not
  derive `effect_uncertain`. The attempt records do: `redeemed` and `accepted`.
  Sprintctl derives it since 0.39.0. The test has to cover that before the live import.
- The Decision is recorded directly at the service, after the outage. No carrier
  queues Decisions offline.
- A false time inside the history's few minutes is found only where the same time is
  stored twice.
- The `audit` and `knowledge` schemas are not compared.
- PostgreSQL itself is not crashed, and real logins and networks are not exercised.

## The live step

In this order. The import does not start until step 1 has passed.

1. Close two things about the absorb test above:
   - The served evaluation derives `effect_uncertain`, as the
     [preparation note](2026-10-03-s4-evidence-home-preparation.md) requires, and the
     test expects it. Sprintctl derives it since 0.39.0; the test does not expect it yet.
   - The test passes against the service release that is live that day. It passes for
     service 0.1.121 with Sprintctl 0.37.0, with limits: `effect_uncertain` not
     derived, the Decision not made offline, the `audit` and `knowledge` schemas not
     compared. Another release needs new pins and a new pass.
2. The storage and importer login must be provisioned first. auditctl 0.4.0 must
   judge the lines.
3. Freeze the private archive at one full commit id, with one manifest for each owning
   name. The archive is the only source: known omissions are settled first and listed
   privately, and nothing is committed to a project repository for the import.
4. Someone other than the preparer reads and accepts each review.
5. Rehearse exactly that input on a disposable database. Take a backup.
6. Approve, import, compare. Any difference: undo. If all match, close the manifests.
7. Point auditctl's hooks at local rotated files only, so that no new shard commits
   appear.
8. Record the soak: `T0` is the verified cutover, `T1` is 90 days later. File a dated
   item for `T1` to retire the auditctl adapter, its release line and
   `scripts/check_append_only_shards.py`. All of them stay in place until then.

Needed from the operator:

- a go-ahead and a time for the live import, and later for the hook change;
- the storage owner's connection for `approve`, `undo` and the comparison, and the
  importer's login switched on for the import only.

## Acceptance of `agentops#2485`

| Criterion | State |
| --- | --- |
| Design note on main: schema, gate procedure, authority direction | met when this merges |
| Soak start and end dates in the note | waits for the live step |
| Digest comparison prints no differences | met for the rehearsal; the live import waits |
| Absorb test repeated, effective state compared | met with limits, on disposable databases for service 0.1.121: `effect_uncertain` not derived, the Decision not made offline, `audit` and `knowledge` schemas not compared ([result](../evidence/2026-12-26-s4-absorb-gate.json)); repeat for the release that is live at the import |
| No new shard commits after the hook change | waits for the live step |
| Shard check and auditctl release line still in place | met |
| Dated item for their retirement | waits for the soak start |
