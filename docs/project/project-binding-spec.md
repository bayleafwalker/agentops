# Project Binding Specification

Status: **draft** (kctl capture pending acceptance)

A **project** is a projection over repo bindings, never an authority. It declares which repos
belong together, how their sprintctl backlogs union, and what shared instruction content
distributes to each — nothing else. Repos stay ignorant of projects: nothing in a member repo's
code, config, or sprintctl state records that it belongs to one. Deleting or forgetting a
project.toml costs nothing but the union view and the render.

This spec gates every other project-scoping backlog item (sprintctl-project-union,
render-command, project-folder-materialization, and the three migrations). It defines the
project.toml schema, the home-repo convention, the single-repo (in-place) degenerate case, the
render contract, the precedence rule, and works the aligned-equity boundary case through
explicitly.

## Target end state

Three projects: **vuoro** (ecosystem-rename-decision has landed and is propagated in places;
the project's `display_name` adopts it here — see §1a. The repo directory and sprintctl/dispatch
`repo_id` remain `agentops` until the mechanical rename lands elsewhere; `home_repo` tracks
`repo_id`, not `display_name`), **appservice** (single-repo, in-place), **homelab-analytics**
(+ aligned-equity, boundary flags). All other repos in `/projects/dev/` stay standalone and
untouched. Agents normally run from project scope; direct repo sessions remain fully supported
and behave exactly as they do today.

## Hard invariants

These hold across every item downstream of this spec, not just this one:

- **Standalone repos see zero behavior change.** No `project.toml` anywhere in a repo's
  ancestry (repo root or a project folder) means nothing about that repo's sprintctl, render,
  or dispatch behavior differs from today.
- **Local SQLite mode is unchanged.** `--project` union may decline to union across repos in
  local mode (see sprintctl-project-union); it must never alter single-repo local behavior.
- **Native-runtime isolation is retained.** Execution worktrees belong to the
  selected native harness/runtime and are identified by repository plus
  immutable revision, never by a project-folder path. The retired
  `actionq-dispatcher` creates no worktrees and has no project behavior.
- **No new state store.** A project is a projection: `project.toml` plus deterministic render
  output committed into member repos. There is no project database, no project_id column in
  sprintctl, no runtime service that "knows" about projects.

## Project definition versus materialization instance (implemented clarification, 2026-08-02)

This specification's **project** remains the logical, source-controlled binding: it describes
members, a home repository, shared guidance, and backlog projection. It is not a writable
workspace. A generated project folder is instead a **materialization instance** of one project
binding for a local session. One logical project can have zero, one, or many instances; an
instance carries no independent project, sprint, queue, deployment, or runtime authority.

This clarification is implemented by the v2 materializer foundation documented
in [`project-folder.md`](project-folder.md): distinct instance modes and branch
identities, local leases, context provenance, and checked destruction. It is not
a claim of distributed workspace authority or filesystem-enforced read-only
access. Writable instances are derived and ephemeral, but destroyable only
after clean-state verification—not inherently “disposable.”

`/projects/dev/<repo>` may be called a local anchor checkout: it is the host-local source of Git
objects and worktree registration. It is not a portable Git authority. Execution and dispatch
contracts identify repository, immutable commit SHA, and their execution envelope, rather than
assuming arbitrary state in an anchor checkout or materialized member worktree.

## Historical terminology collision (superseded)

The retired actionq-dispatcher config (`config.py` in Git history) used
`project` to mean *a single
configured repo* (e.g. `working_dir = "{worktree_root}/{project}/{action.id}"`, where `project`
is the dispatcher's per-repo config key). That is a different, older, and unrelated sense of the
word from the multi-repo `project.toml` this spec defines. The configuration no
longer exists on the tombstone's current branch and is retained here only to
explain old evidence.

## 1. project.toml schema

Schema:

```text
/projects/dev/agentops/docs/project/schemas/project.schema.json
```

Examples:

```text
/projects/dev/agentops/docs/project/examples/agentops.project.toml
/projects/dev/agentops/docs/project/examples/appservice.project.toml
/projects/dev/agentops/docs/project/examples/homelab-analytics.project.toml
```

| Field | Type | Notes |
|---|---|---|
| `schema_version` | int, const `1` | Mirrors `manifest.schema.json`'s convention. |
| `project_id` | string (UUID v4) | Minted once at project creation. Immutable — no tool (render, sync, migration) ever regenerates it. |
| `display_name` | string | Human-facing name. |
| `home_repo` | string | A `repo_id` that must also appear in `members`. Hosts the backlog convention (§2) and render sources (§4). |
| `members` | array of tables, min 1 | See below. |

Per-member fields:

| Field | Type | Notes |
|---|---|---|
| `repo_id` | string | Matches the repo's sprintctl `repo_id` and `*.dispatch.json` `repo_id`. |
| `backlog` | bool | Include this repo in `--project` union views (sprintctl-project-union). |
| `render` | enum: `full` \| `baseline` \| `none` | Instruction distribution level (§4). |
| `relationship` | enum, optional | Descriptive relationship: `implementation`, `planning-authority`, `execution-authority`, `deployment-owner`, `governance`, `tooling`, or `reference`. Defaults to `implementation`; never grants authority. |
| `access` | enum, optional | Materialization boundary: `write` or `reference`. Defaults to `write`. `reference` uses a detached, filesystem-read-only worktree and receives no render writes. |
| `path_notes` | array of strings, optional | Free-text agent guidance for this specific binding. Read directly from `project.toml`, never rendered into a file. |

**Retired, no successor** (`docs/plans/2026-09-17-target-state.md` TS-3): role
and skills are observed at session start, not compiled, so a compiled
`role_presets` table has no place in the target state. The description below
is historical. The record of skill use is the session binding's
`instructions.skills` read with `instructions.skill_coverage`; a manifest's
`skills.selected` only configures distribution and validation.

An optional `role_presets` table provides project-scoped model/behavior defaults
for `planner`, `worker`, and `reviewer`. The preset vocabulary is deliberately
small (`Sol`/`Luna`, `xhigh`/`high`, and `read-only`/`write`); it is descriptive
dispatch configuration only and cannot grant repository, queue, release, or
deployment authority. The Vuoro binding uses Sol/xhigh read-only for planning
and review, and Luna/high for workers.

`schema_version` and the `repo_id` pattern (`^[A-Za-z0-9._-]+$`) reuse
`schemas/dispatch-manifest.schema.json`'s conventions directly, so a repo_id is guaranteed to
mean the same thing in a dispatch manifest and in a project binding.

### 1a. UUID discipline: `agentops.toml`

`project_id` is a random UUIDv4, minted exactly once at project creation, stored as a plain
string, never regenerated by any tool.

"Discipline" here means a registry, not just a convention: `agentops.toml` at the agentops repo
root (`/projects/dev/agentops/agentops.toml`) is the ecosystem-wide, append-only ledger of every
minted project. Created now, as part of this spec's own project setup, seeded with the three
draft projects below — see `agentops.toml` at the repo root, committed alongside this doc.
Whoever mints a `project_id` — project-binding-spec's own drafting (this doc), or later
project-folder-materialization's `setup` verb, or an in-place migration (appservice-in-place,
ha-ae-boundary-migration) — checks `agentops.toml` for collision before minting and appends the
new entry after. This is a normative requirement on those items, not just this spec's own
bookkeeping; carried forward as a note on sprintctl items #1181, #1182, #1183.

This is not a new state store in the sense the hard invariants forbid: `agentops.toml` is a
git-committed, append-only ledger — structurally the same kind of artifact as `project.toml`
itself, not a database or runtime service. Nothing reads it at runtime except the minting step.

Shape (illustrative, not schema-enforced — small enough not to warrant a separate JSON Schema):

```toml
[[projects]]
project_id = "<uuid4>"
display_name = "<string>"
home_repo = "<repo_id>"
```

Also resolves what "cockpit" means as a project member (previously an open question): it is not
a separate repo. `agentops/apps/web` is the agent-cockpit operator UI, part of the agentops home
repo itself — modeled as the home repo's own member entry, not a fourth member. See the agentops
draft's `path_notes`.

### 1b. actionq-dispatcher membership (superseded)

Previously an open question — assessed here rather than left pending. `actionq-dispatcher` is
its own git repository but has no sprintctl `repo_id` and no `*.dispatch.json`; §1's schema binds
members by `repo_id`, so it has nothing to attach a peer `[[members]]` entry to today. Two options
were on the table: onboard it as a full peer member (register a `repo_id`, author a manifest —
real prerequisite work, not a spec-level decision), or treat it as logically part of `actionq`
(same product, split into a second repo by convention, e.g. isolation for dispatcher-specific
tooling) without a schema-level "sub-member" concept.

That decision was superseded by the served-mode enrollment on 2026-07-30. `actionq-dispatcher` gained its own
`repo_id`, dispatch manifest, and local served backend marker, so it is a peer `[[members]]`
entry in the canonical Vuoro project. This changes project visibility and Sprintctl tenancy only:
it remains a transparent compatibility launcher, while `actionq` retains queue, worktree,
execution-policy, and settlement authority. No project-schema hierarchy was added.

The enrollment was superseded again on 2026-08-20. Version 0.2.0 is an
inactive fail-closed tombstone, so the canonical binding retains it only as a
reference member with `backlog = false`, `render = "none"`, and no dispatch or
runtime authority. The served identity may remain as historical state; it is
not a reason to schedule or reinstall the package.

## 2. Home-repo convention

Cross-cutting work items — items that span more than one member repo, or are about the project
itself — live in the **home repo's** sprintctl backlog. No schema change: this is pure
convention, enforced by whoever files the item, not by tooling. (This document's own backlog
items are filed this way: agentops sprint #380, track `project-scoping`.)

Revisit only if it demonstrably chafes in practice — see the project-scoping-retrospective item.

## 3. Single-repo degenerate case (in-place mode)

In-place is a **topology**, not a code path. A project with exactly one member is not special-cased
in the schema or in any tool: `members` always has at least one entry, and every downstream tool
(union, render, folder materialization) operates generically over N members where N can be 1.

What makes a project "in-place" is where `project.toml` lives:

- **In-place**: `project.toml` sits at the home repo's root (sibling to its `*.dispatch.json`).
  No project folder exists. No worktrees exist. `--project` resolution from cwd finds the file
  directly by walking up from the working directory.
- **Materialized**: `project.toml`'s canonical copy still lives at the home repo's root (same
  rule), but a separate project folder (project-folder-materialization, item 4) holds worktrees
  of every member plus a mirrored copy of resolved context for agent-session convenience.

The implemented setup/sync layout and its safe Git behavior are documented in
[`project-folder.md`](project-folder.md). The folder contains derived worktrees
and resolved context only; it never becomes another copy of project truth. The
v2 implementation supports multiple identified local instances while retaining
the owning repositories and tools as the only authorities.

`project.toml`'s canonical location is *always* the home repo's root — in-place and multi-repo
projects differ only in whether a project folder additionally exists, never in where the source
of truth lives. This is why in-place needs nothing from project-folder-materialization (item 4):
there is no folder to build.

For a single-member project, `render` is typically `none` (see appservice example): there is no
second repo to source a baseline from, so there is nothing for render to produce. This is a
consequence of the render contract, not a special rule — see §4.

### Appservice migration availability (2026-07-19)

The first in-place migration attempt confirmed that the topology itself remains
near-noop, but the canonical private appservice repository is not present in
the devbox-vm workspace. `/projects/dev/appservice` currently contains only
untracked local harness settings and is not a Git worktree; the private
repository is intentionally not published under the public GitHub owner. Do
not initialize that directory, create project truth outside the owning clone,
or treat the draft example and UUID registry entry as an instantiated project.

Item `#1182` therefore remains blocked on making the canonical appservice clone
available in an authorized environment (or running the migration from the
workstation/shared clone). Once available, the acceptance path is still exactly
the generic one-member path: add the registered binding at the repository root,
confirm the `render = "none"` no-op, run a path-free `--project` read from that
repository, and commit the small owner-repo diff.

## 4. Render contract

### Source layout

Project-level render sources live at `<home_repo>/.project/sources/*.md`. Each fragment file
carries a small YAML-style header declaring which render levels include it, mirroring the
`name:`/`description:` frontmatter idiom already used by every `SKILL.md` in this repo:

```markdown
---
render_levels: [baseline, full]
---

<fragment content>
```

A fragment tagged `full` only is excluded from `render: baseline` members by construction — this
is how the AE boundary (§6) is enforced structurally rather than by discipline.

Per-member overrides live in the **member's own repo**, reusing the overlay convention already
established for dispatch manifests (`AGENTS.md`: "repository-specific overlays under
`.agents/overlays/`"): `<member_repo>/.agents/overlays/<repo_id>.project-overrides.md`. Overrides
are additive deltas, never full copies of the baseline.

### Output

Render produces one generated file per member with `render != none`:
`<member_repo>/.agents/project.generated.md`, containing:

1. A provenance header (below).
2. Every source fragment whose `render_levels` includes the member's render flag, concatenated
   in the order they appear in `.project/sources/` directory listing sorted lexically (stable,
   filesystem-independent ordering — same discipline `sync_skills.py` uses for its tree walk).
3. The member's own override fragment, if present, appended last.

Baseline-then-override, concatenated in that fixed order, in the same file, is the entire
precedence rule — see §5.

The member's own `AGENTS.md` gets exactly one additive, idempotent, sentinel-delimited block
inserted (created if `render != none` and the block doesn't exist yet; never touches anything
outside the sentinels):

```markdown
<!-- agentops-project-pointer:start -->
See `.agents/project.generated.md` for cross-repo project context (agentops-managed; do not hand-edit).
<!-- agentops-project-pointer:end -->
```

Rendered files (`.agents/project.generated.md` and the pointer block) are committed into member
repos as `chore(render)` commits, segregated from substantive changes (render-command, item 3).

### Provenance header

No timestamps — timestamps break the "two consecutive renders are byte-identical" acceptance
test for render-command. Content hashes only, sha256 over the ordered, concatenated source
fragment bytes at that render level (same algorithm as `sync_skills.py`'s `tree_digest`):

```markdown
<!-- agentops-render: DO NOT HAND-EDIT
     project_id: <uuid>
     project: <display_name>
     member: <repo_id>
     render: <full|baseline|none>
     source_bundle_sha256: <sha256 of ordered fragment bytes at this render level>
     tool: agentops-render/v1
-->
```

### Determinism

Fixed inputs (`project.toml` + `.project/sources/*.md` + the member's override file) plus fixed
ordering (lexical fragment order, then override last) plus no timestamps yields byte-identical
output on every run against unchanged inputs. This is the acceptance test for render-command.

### Drift

Two distinct kinds, both are "drift," both fail the Tier 0 hook:

- **Stale render** — sources changed since the last render. Detected by recomputing
  `source_bundle_sha256` from current sources at the member's render level and comparing to the
  header's declared value in the on-disk generated file. Mismatch = stale.
- **Hand-edited** — someone modified the generated file directly. Detected only when the bundle
  hash *matches* (sources haven't changed): recompute the full deterministic body from current
  sources and compare byte-for-byte against the on-disk body (excluding the header, which already
  carries its own hash check). Mismatch = hand-edited.

Wire the check into the same hook surface the golden-child skill's `sync_skills.py` currently
occupies (`scripts/sync_skills.py` — `check`/`--apply`, dirty-worktree
refusal, hash comparison). render-command (item 3) supersedes `sync_skills.py`'s mechanical
sync function for anything expressible as a project render; `sync_skills.py` itself is unrelated
tooling (shared *skill* trees, not project instruction content) and is untouched by this spec.

The implemented command and operator workflow are documented in
[`project-render.md`](project-render.md). The canonical `golden-child` skill is
semantic-escalation-only: missing, stale, or hand-edited output is always routed
to the deterministic renderer, never merged by an agent.

Implementation reconciliation: no canonical or workspace-local golden-child
skill existed when render-command work began; repository history contained only
this specification's references to one. The new canonical skill therefore
preserves the intended escalation name and boundary, but it does not claim a
mechanical predecessor or an implicit file mapping that cannot be verified.

## 5. Render order and semantic precedence

Exactly one rule, stated once, here: **project baseline, then repo-specific override,
concatenated in that order into one file at render time.** There is no runtime resolution —
by the time an agent reads `.agents/project.generated.md`, precedence has already been baked
into the linear order of the text. Agents never choose between baseline and override; they read
one file, top to bottom, where later text (the override) is the more specific, more current
statement for that repo.

That is a textual render-order rule, not a general semantic authorization merge. For an active
materialization instance, the operating policy is: safety and authority restrictions use the
most restrictive applicable rule; repository ownership remains authoritative; shared terminology
is additive; commands and local paths use the nearest applicable scope; active project-binding
metadata wins; and secrets or credentials are never aggregated from member repositories. Free-form
Markdown cannot automatically prove semantic conflict resolution, so context provenance must be
inspectable and automated authority merging is out of scope until relevant declarations are
structured.

## 6. Worked case: aligned-equity

Project: `homelab-analytics`, home repo `homelab-analytics`, member `aligned-equity` bound
`backlog: true`, `render: baseline`.

Draft: `docs/project/examples/homelab-analytics.project.toml` (this doc's appendix).

Walking the separation properties this member binding must hold:

- **AE backlog items appear in the union, attributed to AE.** `backlog: true` is a plain per-member
  flag; sprintctl-project-union (item 2) unions over every member with `backlog: true` and tags
  each item with its origin `repo_id`. No AE-specific code path — this is the generic member loop.
- **AE receives only the shared baseline render.** Enforced structurally, not by convention:
  fragments in `homelab-analytics/.project/sources/` tagged `render_levels: [full]` only are
  excluded from AE's render by the source-selection rule in §4. AE's own `AGENTS.md` and
  `.agents/overlays/aligned-equity.project-overrides.md` are never touched by anything with
  `render: baseline` — override content is member-owned, read from the member's own repo, and
  takes effect via the same append step every other member gets (§5), not a special case.
- **No HA-specific content lands in AE, and vice versa.** A direct consequence of the previous
  point plus the additive-overlay rule: HA-specific guidance either lives in a `full`-only
  fragment (excluded from AE) or in HA's own overlay/AGENTS.md (never distributed at all,
  because render only ever pushes from home repo outward, never pulls a member's local content
  into anything). Acceptance evidence for the ha-ae-boundary-migration item is a diff of the two
  members' rendered outputs proving this.
- **The plugin contract remains the only code-level interface.** aligned-equity's existing
  integration boundary — `aligned_equity.integrations.homelab_analytics` plus the root
  `homelab-analytics.registry.json` — is untouched by any of this. Project source fragments are
  operational/workflow guidance (sprintctl, kctl, dispatch skills); nothing in `.project/sources/`
  may name either repo's internal modules. This is a content rule for fragment authors, not a
  schema constraint, because there is nothing in the schema that could reference code internals
  in the first place.

If any of these needed a special case in the schema or in render's source-selection logic to
hold, that would be a schema defect per this item's acceptance criteria — it doesn't: `backlog`
and `render` as plain per-member flags, plus lexical/tag-based fragment selection, express AE's
binding with the exact same code path every other member uses.

## Appendix: draft project.toml

The three files below are the acceptance-evidence appendix for this item. Each also lives at its
path under `docs/project/examples/` for direct reuse when the corresponding migration item runs.

### vuoro (home repo: agentops)

> **Historical draft snapshot.** The instantiated `agentops/project.toml` and
> `docs/project/examples/agentops.project.toml` are canonical. In particular,
> they now describe ActionQ's removed execution plane and the dispatcher
> tombstone; do not copy the older membership notes below.

```toml
# Draft — see docs/project/project-binding-spec.md, §1a/§1b.
# Canonical location once instantiated (item pilot-agentops-project): agentops/project.toml
#
# display_name is "vuoro" (ecosystem-rename-decision, landed). The agentops
# repository remains the project home while the separately packaged public
# runtime is the `vuoro` member.

schema_version = 1
project_id = "981b2073-d7af-4c28-bff3-3cf807495fba"
display_name = "vuoro"
home_repo = "agentops"

[[members]]
repo_id = "agentops"
backlog = true
render = "none"
path_notes = [
  "Home repo: hosts the project's backlog (sprintctl sprint #380) and render sources (.project/sources/).",
  "Also hosts the agent-cockpit operator UI at apps/web — not a separate project member.",
]

[[members]]
repo_id = "vuoro"
backlog = true
render = "full"
path_notes = [
  "Public runtime repository: owns the transport-only client and modular service shell.",
  "Appservice remains the private deployment authority for development and production overlays.",
]

[[members]]
repo_id = "sprintctl"
backlog = true
render = "full"

[[members]]
repo_id = "kctl"
backlog = true
render = "full"

[[members]]
repo_id = "auditctl"
backlog = true
render = "full"
path_notes = [
  "Owns the repo-local audit index, durable NDJSON evidence shards, and rebuild semantics.",
]

[[members]]
repo_id = "actionq"
backlog = true
render = "full"
path_notes = [
  "actionq-dispatcher (/projects/dev/actionq-dispatcher) is part of this product family through Actionq: same product, split into a second repo by convention. Not a peer member -- it has no sprintctl repo_id or *.dispatch.json yet. Promote to its own [[members]] entry after that onboarding lands.",
]
```

### appservice

```toml
# Draft — see docs/project/project-binding-spec.md, section 3 (single-repo degenerate case).
# Canonical location once instantiated (item appservice-in-place): appservice/project.toml
# (in-place: lives in the repo itself, no project folder, no worktrees).
#
# Sole member's render is "none" by design, not by special-casing: this project has no
# cross-repo baseline to distribute (appservice is the only member), so there is nothing for
# render to produce. If appservice ever gains sibling members, flip render on the affected
# entries — no schema change required.

schema_version = 1
project_id = "5bbc5637-182a-4d2b-bd73-f5343b248ff1"
display_name = "appservice"
home_repo = "appservice"

[[members]]
repo_id = "appservice"
backlog = true
render = "none"
```

### homelab-analytics

```toml
# Draft — see docs/project/project-binding-spec.md, section 6 (AE test case).
# Canonical location once instantiated (item ha-ae-boundary-migration): homelab-analytics/project.toml

schema_version = 1
project_id = "a40e9a1d-cf76-4bae-a330-f62ecc9e59f8"
display_name = "homelab-analytics"
home_repo = "homelab-analytics"

[[members]]
repo_id = "homelab-analytics"
backlog = true
render = "none"

[[members]]
repo_id = "aligned-equity"
backlog = true
render = "baseline"
path_notes = [
  "Semi-private by design: render:baseline means AE receives only source fragments tagged for the baseline level. AE's own AGENTS.md and .agents/overlays/aligned-equity.project-overrides.md remain locally authoritative and untouched.",
  "The plugin contract (aligned_equity.integrations.homelab_analytics + homelab-analytics.registry.json) is the only code-level interface. Project source fragments must not reference either repo's internals.",
]
```

## Open questions — resolved 2026-07-19

All four flagged at first draft were resolved in review rather than left pending:

1. **`agentops.toml` discipline reference.** Resolved: it is a real, intended artifact — the
   ecosystem project registry, created now (see §1a) rather than left to a later item.
2. **"cockpit" as an agentops-project member.** Resolved: confirmed as part of the agentops home
   repo (`apps/web`), not a separate repo. See §1a.
3. **actionq-dispatcher.** Historical resolution superseded twice; it is now a
   reference-only inactive tombstone with `backlog = false`. See §1b and the
   canonical binding.
4. **ecosystem-rename-decision.** Resolved: it has landed and is propagated in places already;
   confirmed name is **vuoro**. Adopted here as the agentops project's `display_name` (the repo
   directory and `repo_id` stay `agentops` until the mechanical rename lands elsewhere — this
   spec only controls `project.toml`, not the repo itself). Note for whoever runs
   pilot-agentops-project: this spec is one of the "places" the rename is now propagated to;
   don't treat it as still-pending when that item's naming check runs.
