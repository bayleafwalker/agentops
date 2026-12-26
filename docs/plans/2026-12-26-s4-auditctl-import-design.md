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

## Direction

This note inherits its direction from TS-6 in the
[target state](2026-09-17-target-state.md) and Decision 199 on `agentops#2480`:
new hosted captures belong to the service's evidence chain, and committed auditctl
shards stay authoritative for history until a verified import. The
[execution decision](../decisions/2026-12-26-execution-alternatives.md) confirms
it: Sprintctl owns acceptance and settlement, evidence outlives every run, and late
submissions are kept with their provenance. It removes no part of the item. It does
keep the work small: scripts run by an operator, no service operation, no console.

## What moves and what stays

| Moves to `work_evidence` | Stays |
| --- | --- |
| Every line of the committed shards, as exact bytes | The shard files in Git, unchanged |
| Its original digests, repository, commit, file and line | auditctl, its release line and its local capture |
| Surviving old index rows, with their typed values | The private index snapshots themselves |
| The digest of the review that lists gaps and class counts | The review file, with the private receipts if its shards are not public |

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
Git, the review and the target it derives every row that should exist, and compares
all columns of every record. It fails if a record is missing, extra, different,
or also held by another import.

## Late and duplicate entries

- An exact copy of a line inside one source keeps its own place, under the same
  event identity.
- Two different lines with one event id stop the import.
- A repeated import returns the first receipts and writes nothing.
- The `approve` command refuses an event that another import already holds.
- Late lines are handled by a new freeze at a later commit. Undo the old import, then
  import the new freeze, which holds old and new lines. Nothing is lost in between,
  because Git still has all of it. This was chosen over adding a second, partial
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

## The live step

In this order. The import does not start until step 1 has passed.

1. Finish the absorb test in the
   [preparation note](2026-10-03-s4-evidence-home-preparation.md): the same work done
   with and without an outage must end in the same state. The
   [October proof](../evidence/2026-10-09-s4-causal-proof/README.md) covers offline
   intake and replay, not derived evaluation or authenticated execution facts.
2. The storage and importer login must be provisioned first. auditctl 0.4.0 must
   judge the lines.
3. Freeze every repository at a full commit id. Lines that were never committed are
   not covered: commit them first or list them as left out.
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
  importer's login switched on for the import only;
- a decision on uncommitted lines, if step 3 finds any. Recommended: commit them to
  their own repository first.

## Acceptance of `agentops#2485`

| Criterion | State |
| --- | --- |
| Design note on main: schema, gate procedure, authority direction | met when this merges |
| Soak start and end dates in the note | waits for the live step |
| Digest comparison prints no differences | met for the rehearsal; the live import waits |
| Absorb test repeated, effective state compared | not met: only offline intake and replay are proven |
| No new shard commits after the hook change | waits for the live step |
| Shard check and auditctl release line still in place | met |
| Dated item for their retirement | waits for the soak start |
