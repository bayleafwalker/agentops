# Historical audit attribution query

This derived query supplies repository attribution for known misfiled records
without editing authored shards, SQLite indexes, producer identity or event
payloads. `attributed_repo_id` is an observation for reporting. It supplies no
capability, membership, grant or owner authority. Original `resolved_context`,
payload digest and producer stream/sequence remain unchanged in the event.

Agentops #2592 describes September 28–30, 2026 records using an earlier approximate
count. The bounded investigation found 1,441 unique IDs across two event types:
`workflow.session` and `dispatch.exit`. Historical explicit worktree creation
commands and paired successful replies resolve 34 aliases, alongside the two
canonical checkouts and one directory inside the Vuoro checkout. No attribution
rule guesses from a project-name prefix. The October investigation found 1,399 of
these; it missed four vuoro-cloud worktrees named `vc-*` (40 records) and the Vuoro
subdirectory (2 records), all on September 29.
The private witnesses and full mapping stay on the capture host.

Use `2026-09-28-through-30.complete.json`. It selects **1,441 records**: 1,122
attributed to vuoro-cloud and 319 to Vuoro. It contains only event IDs, canonical
repository names, byte fingerprints, line positions and recorded Git/source
identifiers. It contains no paths, commands, session identifiers or private
witness payloads. Source commits/blobs name recorded provenance; the query
verifies supplied bytes, not Git ancestry or signing authority.

`2026-09-28-through-30.committed.json` is the earlier revision, kept because its
digest was recorded. It covers 1,017 of the records: 382 more were in a September
30 tail that was not yet committed, and 42 are the ones missed in October. That tail has since been committed
unchanged (`53061cf`), so the complete overlay binds the whole shard.

## Ordinary consumer command

Run from an agentops checkout. Supply physical paths explicitly; the overlay does
not locate stores, follow aliases or resolve host paths:

```sh
python scripts/query_audit_attribution.py \
  --overlay docs/evidence/audit-attribution/2026-09-28-through-30.complete.json \
  --source agentops-2026-09-28-committed=_artifacts/agentops/audit/events-2026-09-28.ndjson \
  --source agentops-2026-09-29-committed=_artifacts/agentops/audit/events-2026-09-29.ndjson \
  --source agentops-2026-09-30-committed=_artifacts/agentops/audit/events-2026-09-30.ndjson
```

Default output is a JSON count/coverage receipt. `--events` adds parsed original
events and their separate attribution; those events may contain sensitive data.
Repeat `--source SOURCE_ID=PATH` to verify another physical copy. Identical records
count once. Conflicting bytes or source repository identities fail closed.
No output is emitted before all snapshots and mapped identities pass validation.
Errors return exit 2 and `status=cannot-determine` on stderr.

A source binds an exact newline-terminated byte prefix, its length, SHA256 and
line count. Later append extensions remain untouched and are reported as unparsed
bytes beyond the frozen snapshot. They never silently enter the result. Exact
mapped event ID, source identity, line and raw-line SHA256 must all match.
Unmapped events retain their original source repository for this report; their
project spelling cannot supply attribution. Duplicate mapping identities,
unknown fields, absent mappings, changed bytes and missing source copies refuse
success. An overlay digest covers its entire canonical sorted JSON body except
the digest field; it binds content, and is not a signature or authorization.

An overlay for an uncommitted tail can be supplied as a second `--overlay`,
together with its explicitly supplied source. It must bind the complete frozen
tail snapshot, name the already supplied committed prefix, and begin at the
following line. It cannot rewrite or replace that prefix.

## Source and integration boundaries

The current source snapshots are:

| Day | Lines | Attributed records |
| --- | ---: | ---: |
| September 28 | 925 | 491 |
| September 29 | 1,357 | 507 |
| September 30 | 864 | 443 |

The remaining records keep their original source repository. #2592 attributes work in
vuoro-cloud and Vuoro checkouts and worktrees, so two groups stay out: sessions in other
repositories (gitops-nixos, appservice, cred-broker and others), and sessions in
temporary directories. At least 20 of the latter did vuoro-cloud work without a checkout:
September 28 line 325 (an unpacked CI artifact), and 19 between lines 4 and 28 of
September 30 (reviews of vuoro-cloud pull requests).

The exact full sorted, newline-terminated ID-set SHA256 is
`1975c394fc040ab56329d59ab19d7e7533eb2c7f5264e540ddb4e4d256ddba7b`.

Existing `auditctl list` reads the owner's SQLite index and has no attribution
join. An ordinary list adapter would be a distinct reviewed owner change; this
script is the current consumer entrypoint. `producer-catalog` intentionally counts
SQLite and shard loci separately, so its producer-census semantics are unchanged.
`cost_per_release` uses session-cost JSONL and Sprintctl exports rather than this
shard corpus.

Future S4 import must bind the same overlay revision and original source bytes in
its explicit import manifest and proposed `source_binding`, and preserve
original digest domains and the historical producer namespace. The new native
run-evidence carrier is not a legacy-import carrier. No actual legacy-import
protocol, S4 import integration or import/rebuild is claimed by this query; that
belongs to agentops #2485.
