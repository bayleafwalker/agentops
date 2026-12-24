# Native skill observation coverage and the dispatch-manifest retirement point

Status: active. Slash-load recording landed on 2026-12-24 (PR 599); manifest retirement is open.
Design of 2026-10-10. Served items:

- agentops#2488 (TS-11/S6: retire dispatch manifests, their schema and
  `sync_skills.py`)
- the measured gap recorded on it (event #4297) after agentops#2481

Governing records:

- `docs/plans/2026-09-17-target-state.md`
  - TS-3 (:41): "Role and skills are observed, not compiled"
  - TS-11 (:49)
  - S6 (:103-105)
- `schemas/session-binding.schema.json`

This document is a contract. It changes no behaviour.

## 1. Problem

TS-11 retires dispatch manifests "once S3 contracts and S6 digests replace
their remaining inputs (skill selection, verification routes)". #2481 made
S6 record loaded-skill digests. The mechanism is a PostToolUse hook on the
`Skill` tool:

- `hooks/session-skill.sh`
- `scripts/session_binding.py:538-553` (`--record-skill`)
- the hook is registered in user settings with the `Skill` matcher

#2481's acceptance (the workstation-local acceptance record, not committed
to this repository) lists three limitations. They are quoted here so the
evidence does not depend on that file:

> "Direct slash skill113345bc recorded no entry: bypasses Skill tool."
> "Only Skill-tool events observed; preloaded skills not qualified."
> "Stable flock assumes local filesystem; preexisting resolver/corrupt-binding
> shape exception caveats persist."

The served record carries the same finding: sprintctl event #4297 on
#2488, summary "Skill hook acceptance covers Skill-tool events; slash loads
still unobserved". Its detail says that a native direct slash in session
`113345bc-9414-4171-8322-c8e7ec5f9de0` invoked `recording-acceptance`, "but
emitted no Skill tool PostToolUse and binding instructions.skills stayed
empty".

One gap is not from #2481. It was observed separately for this document on
2026-10-10: Codex has no skill observer. The registered events in
`~/.codex/hooks.json` are PreToolUse Bash, SessionStart, SubagentStop and
Stop. A generic audit observation emitted at Stop does not observe skill
loads and does not qualify Codex skill coverage.

So an empty `instructions.skills` does not mean "no skill was loaded". The
schema says as much (`session-binding.schema.json:126`). Retiring the
manifest on that basis would replace a declared record with an incomplete
observed one. The blocker note forbids two fixes: reconstructing assumed
skill loads from prompt text, and reconstructing them from compiled
profiles.

A second finding affects #2488's scope. Two of the manifest's fields still
have live readers:

- `risk_surfaces`: `scripts/jev_shadow.py:188-199` and
  `scripts/validate_verification_artifacts.py`. That validator also
  hard-reads the two sections TS-11 names:
  - `skills.selected` and `skills.overlays` (:186-187)
  - `value["verification"]` (:192)
  - it requires `skills` on every risk surface (:203)
  - it refuses risk-surface skills not in `skills.selected` (:212)

  The schema lists `skills` and `verification` under `required`. The
  validator is a standard verification command (`AGENTS.md:16`).
- `hybrid.protected_paths`: `scripts/check_protected_paths.py:67,72`

The saved ActionQ workflows also tell agents to read "the dispatch manifest
(verification commands, test layout, risk_surfaces)"
(`.claude/workflows/vuoro-dispatch-build.js:564,607,710,790`,
`vuoro-dispatch-verify.js:231`). They are migration-impact readers; per
`AGENTS.md`, they remain barred from new work and are slated for retirement.

#2453's measurement still holds for the two fields TS-11 names:

- `skills.selected` has one selecting reader, `scripts/sync_skills.py:202`
- `verification` has no selecting reader (`validate_verification_artifacts.py:192` is a
  shape check)

The schema as a whole is therefore not reader-free.

## 2. Decision

1. **Coverage is declared per load path and recorded in the binding.**
   `instructions.skill_coverage` names each path the harness offers. For each
   path it says whether that path is observed in this session, and by which
   mechanism. An empty `skills` list then means "no skill loaded" exactly
   when every in-use path is `observed`.
2. **Skill tool path: already observed (#2481).** Unchanged.
3. **Native slash path: observed only after a completed transcript scan, from
   the harness's own load record, not from prompt text.** At SessionStart this
   path is `unknown`; SessionStart declares that the harness may offer the
   path, not that it has been observed. When a user invokes a skill as
   `/<name>`, Claude Code
   writes two user records to the transcript:
   - a record whose content is `<command-name>/<name></command-name>` with
     `<command-message>`
   - immediately after it, an `isMeta: true` user record that carries the
     expanded skill body, with no `sourceToolUseID`

   This was measured 2026-10-10 in a workstation-local Claude Code
   transcript (session `8d1e42f3…`, records 355-356, not committed) for
   `/fewer-permission-prompts`. The two records, abbreviated:

   ```text
   {"type": "user", "message": {"content": "<command-message>fewer-permission-prompts</command-message> <command-name>/fewer-permission-prompts</command-name>"}}
   {"type": "user", "isMeta": true, "message": {"content": [{"type": "text", "text": "# Fewer Permission Prompts  Look through my transcripts' MCP and bash tool calls, …"}]}}
   ```

   The second record has no `sourceToolUseID`. A Skill-tool load's
   expansion record carries one; for example, an appservice session record
   has `{"isMeta": true, "sourceToolUseID": "toolu_…"}` followed by "Base
   directory for this skill: …". A built-in command such as `/clear` has
   the first record and no expansion record. The expansion record is
   evidence that a load happened, and its content is what was loaded. The
   recorder reads only that record pair. It never reads the user's
   free-text prompt. A slash token that produced no expansion is not a
   skill load and is not recorded.
4. **Slash observation runs on the existing Stop and SubagentStop hooks.**
   Both are already registered. Each successful hook scans the transcript
   from the last successfully completed checkpoint in the binding and records
   each new slash expansion through the same flock and idempotency path as
   `record_skill`. It marks native-slash `observed` only after a complete
   scan through the captured transcript end and stores a completion marker
   with the checkpoint. `observed` is scoped to the completed transcript
   prefix through that checkpoint, not to the live session as a whole. If a
   later turn may have added transcript data, coverage for the live boundary
   is `unknown` until another successful scan covers it. A missed, failed,
   partial, or unreadable scan leaves coverage `unknown`; it never proves an
   empty skill list. The digest is the sha256 of the expansion body as loaded
   (`loaded_sha256`). The resolver
   also records the on-disk `SKILL.md` path and sha256, when it can resolve
   them, for cross-checking. Observation is turn-granular. That is enough
   for a session record.
5. **Preloaded skills (agent frontmatter `skills:`): unobserved, and kept
   unused by a cheap check.** No agent definition in
   `.claude/agents`, `/projects/dev/.claude/agents` or `~/.claude/agents`
   declares `skills:` today. Until a path observes preloads from a
   harness-emitted record, a lint fails any agent file that declares one.
   Agents are not reconstructed from frontmatter, because that would be the
   compiled-profile inference the blocker forbids.
6. **Codex: skill coverage remains unobserved.** Codex bindings record
   `skill_coverage: [{path: "codex", status: "unobserved"}]`. Codex sessions
   do not count toward any TS-3 claim until a Codex-side observation is
   qualified.
7. **Retirement: the smaller safe path. Nothing in the manifest is
   deleted by #2488.**
   - The `skills` and `verification` sections are coupled to
     `risk_surfaces` through `validate_verification_artifacts.py`:
     risk-surface skills must be a subset of `skills.selected`, and
     `verification` is read unconditionally.
   - Deleting them while `risk_surfaces` still depends on the current
     validator would break a standard verification command and leave
     `risk_surfaces[].skills` validated against nothing. Its validator must
     move to a named owner or the policy and validator must be explicitly
     retired under target-state policy before those sections are removed.
   - #2488 therefore delivers the observation half of TS-11's
     precondition:
     - the coverage contract
     - the slash scan
     - the preload lint
     - the real-session proofs
   - With those in place, the binding's `instructions.skills` becomes the
     record of skill *use*, as TS-3 requires.
   - The manifest's `skills.selected` stays, but it is demoted to
     distribution and validation configuration. It is read by
     `sync_skills.py` (which skill trees to copy into `.agents/skills/`)
     and by the validator. It is no longer described as a record of
     selection.

   The TS-11 policy-retirement work moves to a follow-up item. That item
   inventories current readers and records the target-state disposition
   before retiring policy:
   - schema sections and their `required` entries
   - `validate_dispatch_manifest.py`
   - `validate_verification_artifacts.py:186-212` and its tests
   - `sync_skills.py`'s manifest read
   - `risk_surfaces` and its validator sequencing remain a live dependency:
     any removal must first move validation to a named owner or explicitly
     retire it under target-state policy
   - the generic protected-path gate needs an explicit target-state decision:
     retain it under a named owner or retire it. A new home is required only
     if the gate is retained
   - saved ActionQ workflow readers are migration impact only and should be
     retired; they are barred from new work and do not require preservation as
     active manifest consumers

## 3. Alternatives rejected

| Alternative | Why rejected |
|---|---|
| Parse `/name` from the UserPromptSubmit `prompt` | That is reconstruction from prompt text, which event #4297 forbids. A typed slash may be a built-in, a typo or a failed load. |
| Record skills from the compile-time profile or agent frontmatter | Compiled-profile inference contradicts TS-3 ("observed, not compiled") and the blocker note. |
| Stop-time digest of the on-disk `SKILL.md` only | The file can change between load and Stop. The expansion body is what the model actually saw, so it is the primary digest. The file digest is a cross-check. |
| Retire the whole manifest and schema now, as #2488's scope says | `risk_surfaces` and the generic protected-path gate have current readers (§1). Their target-state disposition and validator sequencing must be decided before policy retirement. Saved ActionQ workflow readers are migration impact and are to be retired, not preserved as active consumers. |
| Retire only the `skills` and `verification` sections now | `validate_verification_artifacts.py:186-212` hard-reads both, and the schema marks them `required`. Removing them breaks that validator, and `risk_surfaces[].skills` would be checked against nothing. Before policy removal, the follow-up must move this validation to a named owner or explicitly retire it under target-state policy. |
| Keep `skills.selected` as the record of skill selection | It is a declared, unobserved record that competes with the observed one. #2488 demotes it to distribution and validation configuration, and the follow-up deletes it with `risk_surfaces`. |
| Require operator sign-off on coverage before retirement | An artificial gate. The real-session proofs and the lint are cheap checks of done work, and they decide it. |

## 4. Contract

### 4.1 `instructions.skill_coverage` (session-binding schema addition)

```json
"skill_coverage": [
  {"path": "skill-tool",   "status": "observed",   "mechanism": "PostToolUse:Skill",            "qualified_by": "agentops#2481"},
  {"path": "native-slash", "status": "unknown",    "mechanism": "Stop|SubagentStop:transcript-expansion", "qualified_by": "agentops#2488"},
  {"path": "preloaded",    "status": "unobserved", "mechanism": null, "guard": "lint:no-agent-skills-frontmatter"},
  {"path": "codex",        "status": "unobserved", "mechanism": null}
]
```

| Field | Values |
|---|---|
| `path` | `skill-tool` \| `native-slash` \| `preloaded` \| `codex` |
| `status` | `observed` \| `unobserved` \| `unknown` (no successful complete observation yet) \| `failed` (an observer for another path failed; native-slash scan failure stays `unknown`) |
| `mechanism` | string \| null |
| `qualified_by` | item reference for the real-session proof \| null |
| `guard` | for an unobserved path that is kept unused, the check that enforces it |

The SessionStart writer fills `skill_coverage` from the harness that started
the session: Claude Code (`skill-tool`, `native-slash`, `preloaded`) or
Codex (`codex`). Native-slash starts as `unknown`; a successful
Stop/SubagentStop scan may mark it `observed` only through that scan's
completed transcript boundary. This is prefix-scoped evidence, not a claim
about later live-session turns. If the reader's relevant boundary is newer
than the completion marker, or the marker is absent or mismatched, coverage
for that boundary is `unknown`. A failed or missed completion leaves it
`unknown`. Reader rule: `skills: []` means "no skill loaded" only if every
in-use path is `observed` through the relevant completed boundary, or is
`unobserved` with a passing `guard`. `unknown` never proves an empty list.

### 4.2 `instructions.skills[]` entry additions

The existing required fields are unchanged:
`{name, path|null, sha256|null, resolution, loaded_at}`. New fields:

| Field | Values |
|---|---|
| `observed_via` | `skill-tool` \| `native-slash` |
| `loaded_sha256` | sha256 of the loaded body. For `native-slash`, the `isMeta` expansion content, or null when the command had arguments. For `skill-tool`, null (the file digest is the observation). |
| `transcript_ref` | `<transcript basename>:<line>` of the expansion record. Native-slash only. A pointer, not content. |

Idempotency key: `(observed_via, name, digest, transcript_ref)`, where the digest is
`loaded_sha256` for `native-slash` and `sha256` for `skill-tool`.

### 4.3 Transcript scan cursor

`instructions.skill_scan`: `{transcript_path_sha256, offset_bytes,
completed_at, completion_marker}`. `offset_bytes` is the end offset of the
last successfully completed scan, and `completion_marker` binds that boundary
to the transcript identity and SHA-256 of its bytes through `offset_bytes`.
Path and byte count alone cannot establish a match after transcript replacement.
It is written only after the scan reaches its captured
transcript end without errors. The marker proves coverage only through that
offset; if the live transcript or requested evidence boundary extends past
it, native-slash coverage for that boundary is `unknown` until rescanned. A
missing or mismatched marker also means `unknown`. The scan reads from
`offset_bytes`. A record pair qualifies only if all of the following hold:

1. The first record is `type: "user"`, with string content containing
   `<command-name>/<name></command-name>`.
2. The next record of `type: "user"` has `isMeta: true` and no
   `sourceToolUseID`.
3. The `<name>` is not in the harness's built-in command list. This is
   belt and braces, because built-ins have no expansion record anyway.

Plugin skills (`plugin:skill`) are recorded with `resolution: unresolved`
and, without arguments, a non-null `loaded_sha256`.

### 4.4 Errors and failure behaviour

The hooks never block the session. They run with `|| true`, which is
existing behaviour. A failed, missed, partial, unreadable, or corrupt scan
does not write native-slash coverage as observed; it remains `unknown`.
Cursor beyond EOF indicates rotation: restart at 0, use idempotency to avoid
duplicates, and advance the checkpoint only after a successful complete
scan. Any data after the last checkpoint leaves coverage for the newer live
boundary `unknown` until rescanned. A missed Stop/SubagentStop similarly
leaves the path `unknown`.

## 5. Verification plan

1. **Unit tests** in `scripts/tests/test_session_binding.py`, with
   transcript fixtures:
   - a slash skill pair → one entry
   - `/clear` → none
   - free text mentioning `/recording-acceptance` → none (the
     prompt-reconstruction falsifier)
   - a Skill-tool expansion with `sourceToolUseID` → no duplicate from the
     scan
   - a re-scan → idempotent
   - cursor past EOF → reset, with no duplicates; do not advance the
     completion marker until the complete rescan succeeds
   - partial/read failure or a missed Stop → coverage stays `unknown`
   - successful scan followed by a later slash expansion before the next
     Stop → prior checkpoint covers only the old prefix; the newer boundary
     remains `unknown` and cannot prove `skills: []`
2. **Real-session proofs**, recorded as an acceptance artifact like #2481's:
   - (a) direct `/recording-acceptance` in a fresh workstation session,
     followed by a successful completed Stop/SubagentStop scan: the binding
     has one `native-slash` entry, the completion marker covers the expansion
     through the tested boundary,
     and, invoked without arguments, `loaded_sha256` equals the sha256 of the
     expansion record's content
   - (b) a no-skill session at a captured boundary after a successful
     complete transcript scan: `skills: []`, native-slash observed with zero
     entries through that boundary, and every other in-use coverage entry
     observed or guarded; later unscanned data cannot use this proof
   - (c) a Skill-tool session: still recorded, not duplicated by the scan;
     native-slash becomes observed only through a successful complete scan
     boundary; a later live turn is unknown until scanned
3. **Lint:** `scripts/check_agent_skills_frontmatter.py` (new) fails on any
   `skills:` key in agent definitions under the three agent directories. It
   is wired into `scripts-tests.yml`.
4. **#2488 re-check** (its scope step 1). Re-run #2453's greps on
   `origin/main`. Confirm that `skills.selected` has one *selecting*
   reader (`sync_skills.py:202`) and that `verification` has none. Then
   record every non-selecting reader for the follow-up:
   - `validate_verification_artifacts.py:186-212`
   - `validate_dispatch_manifest.py:100-107`
   - the schema's `required` list

   For #2488, the check of done work is that AGENTS.md,
   `docs/project/project-binding-spec.md` and
   `docs/dispatch/dispatch-manifest.md` no longer describe `skills.selected`
   as the record of which skills a session used. Each of them points to
   `instructions.skills` with `skill_coverage`.

## 6. Migration

1. **Implement in this order:**
   - the §4.1-§4.3 schema additions, with defaults that keep old bindings
     valid (missing `skill_coverage` means "unknown")
   - the scan in `session_binding.py`, invoked from the existing Stop and
     SubagentStop hook scripts
   - the lint

   No new hook registration is needed.
2. **Prove** §5.2 (a)-(c) and record the artifact on #2488.
3. **Re-describe, do not delete (#2488):**
   - AGENTS.md, `docs/project/project-binding-spec.md` and
     `docs/dispatch/dispatch-manifest.md` describe `skills.selected` as
     distribution and validation configuration. They name
     `instructions.skills` plus `skill_coverage` as the record of skill use.
   - No schema, validator, script or CI step changes.
4. **Amend #2488's acceptance.** Its current acceptance is not achievable
   without breaking `validate_verification_artifacts.py`:
   - `git grep -l 'dispatch.manifest\|sync_skills'` returning only retired
     docs
   - the three files deleted

   Replace it with §5.1-§5.4. File one follow-up item covering:
   - the schema `skills` and `verification` sections and their `required`
     entries
   - `validate_dispatch_manifest.py`
   - `validate_verification_artifacts.py:186-212` and
     `scripts/tests/test_validate_verification_artifacts.py`
   - `sync_skills.py`'s manifest read, with its distribution role kept
     under an explicit skill list
   - current `risk_surfaces` readers and validator sequencing, with a named
     owner or explicit target-state retirement before policy removal
   - the generic protected-path gate's explicit retain-under-new-owner or
     retire disposition before policy removal
   - saved ActionQ workflow readers as migration impact; retire them rather
     than requiring an active manifest consumer or new home

   The follow-up must record these target-state dispositions before retiring
   the associated policy. A named home is required only for retained
   functionality.

## 7. Implementation record (2026-12-23)

### 7.1 Differences from the contract above

Measured on 520 local Claude Code main-session transcripts, counts and structure only. They
hold 11 slash-path loads in 11 sessions; the scan finds all 11.

- **The expansion must be the command record's child** (`parentUuid`), not only the next
  user record. Commands that load nothing, such as `/clear`, were followed by an unrelated
  `isMeta` record 5 times, which §4.3's record test alone cannot tell from a load. All 11
  expansions had the link.
- **The command record may itself be `isMeta`, with no slash in its name.** The harness writes
  that form when it invokes a skill for the user: 7 of the 11 loads. §2.3 describes only the
  other 4, and the first version of this scan missed the 7 while calling itself complete.
- **When in doubt the scan is incomplete**, so `unknown`: an expansion with no command, a second
  one for the same command, one of a harness-local command, a command outside the harness-local
  list that shows no expansion (a refused name, or a skill run in a fork), an unfamiliar
  command record, or a transcript named for another session. Plain loads around the doubtful
  record are still recorded. 4 of the 520 transcripts read `unknown` for this reason.
- **A Skill call is checked against the recorded list.** The PostToolUse recorder can fail like
  any hook, so `--read-skills` compares the names of the Skill calls in the transcript, and in
  its subagents' transcripts, with the recorded entries. A missing name makes `skill-tool`
  `unknown`. A call whose result is an error loaded nothing. Names are compared, not counts: a
  second load of an already recorded skill that the hook missed is not noticed.
- **`loaded_sha256` is stored only for a load without arguments.** The harness substitutes
  arguments into the body and nothing marks where they are, so a digest of the expansion would
  let someone who has the binding and the skill body confirm a guess at a short argument.
  Bindings can outlive their transcripts. It is null unless the command record
  holds only known elements with nothing but the skill's name, and null when the expansion has
  an `ARGUMENTS:` line; `sha256` still names the file and `transcript_ref` tells two loads
  apart. Limit: if a harness substituted arguments into the body and left them out of the
  command record, nothing in the transcript would show it. In local
  transcripts 1 of 11 loads had arguments, and it showed both signs.
- **`skill-tool` is `observed` only when a declared settings layer registers the hook**, and
  `preloaded` carries its guard only when the lint passed at SessionStart. Plugin-supplied and
  `--agents` definitions are outside the lint's directories.
- **The scan runs from the hook scripts already registered** for Stop (`log-session-cost.sh`)
  and SubagentStop (`subagent-exit.sh`). No registration changes. Both start it
  detached, the Stop hook after its cost record, so it can delay neither that record, the turn
  nor an agent's report. It waits at most 10 s for the binding lock and then gives up, which
  reads as `unknown`. The slowest scan took 3.1 s.
- **The harness appends records after the Stop hook**, so the live end of a transcript is
  usually past the marker. Rescan before asking about a finished session, or pass the marker's
  offset as `--boundary`.
- A slash command file and an MCP prompt produce the same record pair as a skill and are
  recorded the same way, `unresolved` when no `SKILL.md` matches.

### 7.2 Remaining readers, by manifest section

Counted across the repositories under `/projects/dev`. "Reader" means code or a prompt that
uses the value; shape checks are listed separately.

| Section | Readers | Shape checks | Disposition |
|---|---|---|---|
| `skills.selected` | `sync_skills.py` | both validators; `risk_surfaces[].skills` must be a subset | keep: distribution configuration |
| `skills.overlays` | saved workflow prompts | both validators | keep |
| `verification` | saved workflow prompts name its commands | `validate_verification_artifacts.py`, schema | removable once the prompts read `AGENTS.md` |
| `risk_surfaces` | `jev_shadow.py`, saved workflow prompts, `AGENTS.md`; vuoro `scripts/verification_profile.py` | `validate_verification_artifacts.py`, which homelab-gitops-template CI runs from agentops `main` and vuoro CI runs pinned | live; move, never drop |
| `hybrid.protected_paths` | `check_protected_paths.py`, `dispatch_publish_check.py`; vuoro `scripts/verification_profile.py` | schema | live safety check; move, never drop |
| `hybrid.hand_pass_actors` | `check_protected_paths.py` | schema | moves with `protected_paths` |
| `hybrid.enabled`, `worker_routes`, `commands` | none here; actionq tests read their own manifest | schema `required` | removable from this repository |
| `hybrid` worktree, timeout, cost and token limits | none | schema | removable from this repository |

`sync_skills.py`, `validate_dispatch_manifest.py` and the schema therefore all still have live
readers and stay.

### 7.3 New homes

- **`protected_paths` and `hand_pass_actors`**: `.github/protected-paths.json` in each
  repository, owned by that repository's `protected-paths` workflow and still read from the
  base commit. `dispatch_publish_check.py` and vuoro's `verification_profile.py` must read the
  new file before any manifest drops the old section, and the new file must list itself.
- **`risk_surfaces`**: `verification/risk-surfaces.json` in each repository, owned by the
  stateful verification contract, whose validator already owns `verification/`. The check of
  `risk_surfaces[].skills` then uses that validator's own skill set instead of
  `skills.selected`.

Until those moves land in every repository that has the sections, the manifest remains their
home.
