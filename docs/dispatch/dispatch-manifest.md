# Dispatch Manifest

The dispatch manifest is the repo-local contract that lets `actionq` route work without reading
repo prose. It is intentionally smaller than `AGENTS.md`: it names the repo's adoption level,
shared skills to distribute, routing defaults, verification families, and hook publishers.
It may also provide a default `dispatch_group_id` for cockpit grouping, although
the per-dispatch payload value is the authoritative grouping key for lifecycle rows.

Schema:

```text
/projects/dev/agentops/schemas/dispatch-manifest.schema.json
```

Checker: `scripts/validate_dispatch_manifest.py <manifest.dispatch.json> [...]`.
It was deleted 2026-09-17 (S2 item 6) with `templates/dispatch/scripts` and
restored the same day per TS-11 (goal-state target claim: manifests and their
schema stay, and a kept schema must have its checker, until S3 contracts and
S6 digests replace their remaining inputs). It is exercised by
`scripts/tests/test_validate_dispatch_manifest.py` and
`test_manifest_schema_enums.py` in CI (`.github/workflows/scripts-tests.yml`).

The worked `templates/dispatch/examples/*.dispatch.json` fixtures were retired
2026-09-17 (S2 item 6) with the rest of `templates/dispatch`. For a real
manifest, read a member repo's own `agentops.dispatch.json` directly, e.g.
`/projects/dev/agentops/agentops.dispatch.json`.

## v2 instruction provenance

`schema_version: 2` is backward-compatible with v1 and may add an
`instruction_set` source catalog. The catalog records native root-to-CWD
instruction sources (`AGENTS.md` and `CLAUDE.md`) with exact digests, source
revisions, refs, mechanical rule ids, hooks, and optional line budgets. It is
an inspection record; it does not redefine provider precedence.

A dependency-free measurement doctor (`instruction_doctor.py`) used to run
this check from a repository root; it was retired 2026-09-17 (S2 item 6) with
`templates/dispatch`. Its observation half -- the native root-to-CWD walk,
recorded as path plus content digest -- is restored as the `instructions`
field of `scripts/session_binding.py`'s output (TS-3,
`docs/plans/2026-09-17-target-state.md`). It does not compare the walk
against this manifest's `instruction_set` catalog, gates.json or a skill
lock: TS-3 keeps role and skills observed, not compiled, so that comparison
has no successor here.

Reports distinguish `validated`, `degraded`, and `unbound`. A report is
managed-eligible only when its status is `validated` and handling is `none`.
Handling values are `none`, `degraded`, `repair-only`, and `fatal`. The doctor
performs mechanical checks only; prose conflicts are advisory unless a source
declares the same scoped `rule_id`.

## Manifest reconciliation (2026-11-07)

`agentops.dispatch.json` stays, as TS-11 requires: it is not an authority, and
no retirement date is set. It was brought into line with TS-2, TS-3 and the
2026-10-15 product direction:

- **Digests are current and checked.** `instruction_set.sources[].digest` is
  sha256 of the source file's raw bytes. `instruction_set.skill_lock[<skill>]`
  is sha256 of `skills/<skill>/SKILL.md`, the method the retired
  instruction doctor and skill-lock tooling used. Both are *observed* digests,
  not a pin or a materialization source. `validate_dispatch_manifest.py` now
  fails when a recorded digest no longer matches the file. CI runs it with
  `--digests-warn`, which reports stale digests as warnings, because the
  manifest is a protected path and a refresh needs a hand-pass. An
  `AGENTS.md` or skill edit therefore never waits on one. Run
  `python3 scripts/validate_dispatch_manifest.py --refresh agentops.dispatch.json`
  in the next PR that changes the manifest anyway. That rewrites the digests,
  and each source's `source_rev` to the last commit that touched it (left
  alone while the file has uncommitted edits). `skill_lock` is compared only
  when the template root is inside the manifest's repository.
- **`template_root` is relative (`skills`)**, so the check runs against the
  checkout being validated, CI included, not a host path.
- **`instruction_set.role_presets` was removed.** TS-3 holds no role preset in
  the manifest. `project.toml` keeps descriptive Sol/Luna presets as rendering
  defaults only, and they grant nothing.
- **`routing.action_classes.mechanical_bulk` was removed** (OpenCode harness,
  `self_candidate`). Harness and model choice are native (TS-2), and hybrid
  dispatch retired in S2 item 6. The self-candidate ruling moved to
  [a decision record](../decisions/2026-08-26-mechanical-bulk-self-candidate-ruling.md).
  The schema no longer requires `hybrid.enabled`, `worker_routes` or
  `commands`, nor `verification`, and this repository's manifest dropped them
  with the unread worktree and limit fields (agentops#2488). Other manifests may
  still carry them. `hybrid.protected_paths` and `hand_pass_actors` still drive
  the protected-paths gate.

## Routing Precedence

Dispatchers must resolve `harness` and `model` in this order:

1. Action payload explicit fields.
2. Project defaults from the dispatch manifest or generated dispatcher config.
3. Action-class defaults.
4. Single global fallback, only when exactly one harness is configured.

The manifest may use logical `model_alias` values. Provider-specific model IDs belong in
dispatcher runtime config so repos can keep stable policy while providers change model names.
The canonical alias-to-provider mapping is
`model-routing.json`; see [Model Routing](model-routing.md)
for availability, fallbacks, and reasoning-control rules.

## Adoption Levels

- `guidance-only`: AGENTS/mode docs and local verification rules. No actionq dispatch.
- `observable`: audit hooks and artifact publication are enabled.
- `dispatchable`: actionq project config, shared dispatch skills, ACLs, gates, and optional
  sprintctl remote mode are enabled.

## Skills And Overlays

Shared skill templates live under:

```text
/projects/dev/agentops/skills/
```

`skills.selected` is distribution and validation configuration: `sync_skills.py` copies those
trees and the validators check names against it. It is not a record of the skills a session
used. That record is `instructions.skills` in the session binding, read with
`instructions.skill_coverage` (`agentops session-binding --read-skills`); an empty list there
means "none" only when every load path is covered.

Repos should select shared skills in the manifest and commit only overlay fragments for local
differences: domain boundaries, test commands, specialist roster, architecture rules, cluster
safety rules, or escalation rules. Full skill bodies should be copied into a repo only when the
repo has a real behavioral fork.

`sync_skills.py` materializes a consumer's selected canonical skill bodies under
`.agents/skills/` and exposes them to Claude through `.claude/skills/` symlinks. When the template
root is inside the repository being synchronized (the canonical `agentops` repository), it links
`.claude/skills/` directly to `skills/` instead of creating a redundant self-copy.
Saved cross-repository workflows must still carry a complete action contract in their prompts:
project-scoped skill discovery is fixed when an agent starts and is not a reliable runtime
dependency after merely changing shell cwd.

## Stateful Protocol Risk Surfaces

The optional `risk_surfaces` array maps closed stateful subjects to changed paths, shared
verification skills, a default verification depth, and an optional `required_on_change` gate.
Use `context_ids` to bind a surface to the repository-owned v1 context packets
that describe its evidence contract.
Use the `verify` and `reconcile` action classes for these workflows. See
[Stateful protocol verification](state-protocol-verification.md) for modes, overlays, and
data-only context/result packets.

## Hook Contract

Hooks publish facts; they do not decide policy. Hook payloads should include `repo_id`, `actor`,
`runtime_session_id` when available, `action_id` when dispatched, refs (`wi:`, `sprint:`, `sha:`,
`pr:`), summary, and timestamp.

The Tier-0 session-mechanization wrapper is the mechanical superset of this contract for a whole
session rather than one hook payload — see
[Session mechanization contracts](session-mechanization-contracts.md) for the `session-capsule/v1`
and `reconciliation-proposal/v1` schemas it and the periodic scribe produce.

Verification gates are coordinator-owned acceptance inputs: if verification is
required by the work contract, missing or failed evidence must fail closed.
Hooks may publish the resulting facts, but no publisher is itself acceptance
authority.

The schema continues to parse historical `actionq-daemon` and
`dispatcher-gate` publisher names so existing manifests can be migrated
without losing their meaning. New and refreshed manifests must not select
them; use only the actual non-retired evidence destination (`git`, `github`, or
`workspace-cost`) and keep coordinator acceptance separate.

## Runtime Format

The manifest is the portable source for repository defaults consumed by a
frontier coordinator and the selected native harness/runtime. It is not a
worker configuration and does not authorize a queue, daemon, or process
launcher. The retired `actionq-dispatcher` must never read or generate runtime
configuration from it.

## Retired cockpit visibility (historical)

The former cockpit manifest endpoint (`/cockpit/api/dispatch-manifests`) and
`COCKPIT_DISPATCH_MANIFEST_ROOT` setting belonged to the retired agent-cockpit
application, removed 2026-09-16. They are historical migration references, not
current integration requirements. Do not configure new callers around them.

Current manifests remain repository-owned inputs for the selected coordinator
and native runtime, as described in [Runtime Format](#runtime-format); they do
not require a cockpit or generated `_artifacts` copy.

## Hand-pass authorisation

A pull request that touches `hybrid.protected_paths` fails the `protected-paths` CI check unless
its title begins `hand-pass@<sha>:` AND the actor that triggered the run is listed in
`hybrid.hand_pass_actors`. `<sha>` must be the PR's current head sha in full (all 40 hex
characters), so the authorisation covers the commit that was reviewed and nothing pushed after it.
A prefix is refused: 7 hex is 28 bits, which an agent can grind so that a later commit carries the
prefix the operator signed. A plain `hand-pass:` title authorises nothing.

There is no other exemption. A packet's freeze commit registers its oracle under
`hybrid.commands` in `agentops.dispatch.json`; #83 let that through under any `[hybrid]` title,
but a `hybrid.commands` entry is a shell command the dispatcher runs and anyone, an agent
included, can write that title. Packet registration PRs therefore need the same hand-pass.

The workflow is `pull_request_target`: it is read from the base branch, and the checker and this
manifest come from the base commit; the PR head is only ever fetched as data and never executed.
A PR therefore cannot edit the workflow, the checker or the actor list to admit itself, and an
agent token that titles its own PR still fails ("needs the operator to open, edit or reopen the PR
on this head").

Operator procedure, after the final push: copy the full head sha
(`gh pr view <n> --json headRefOid -q .headRefOid`), edit the title to
`hand-pass@<full sha>: <summary>`. The `edited` event is sent by you, so
the check re-runs on that head with you as sender. If anything is pushed afterwards the token no
longer matches and the check fails until you edit the title again.
