# Skill supply-chain boundaries: onboarding, inheritance and retirement

Status: published rules, source side only (AO-K04, agentops#2650, W41-R4),
2026-11-06, revised 2026-12-24. These rules and `scripts/skill_boundary.py` produce source-side
observations. They do not show that any native provider loaded a skill, and
they do not stand in for owner qualification.

## 1. What the inventory records

`python3 scripts/skill_boundary.py inventory skills/<name> [--load-path <rel>]`
prints a deterministic JSON report (`agentops-skill-boundary-inventory/v2`,
`qualification_status: source-observed-not-qualified`). The report has no
timestamps and its arrays are sorted, so the same tree gives the same bytes on
every run.

| Field | Meaning | Unknown handling |
|---|---|---|
| `source` | git origin URL, `HEAD` revision, skill-tree and whole-repository clean state | `unknown` when there is no git, no origin or a failed read. Not inferred. |
| `files[]`, `tree_sha256` | raw-byte SHA-256, size and executable bit of every file in the skill directory | A symlink or non-regular file stops the inventory with an error. |
| `frontmatter` | parsed values, a digest, and `permission_metadata` (every key except `name`, `description`, `license`, `version`, `argument-hint`) | Frontmatter the parser cannot read is `unparsed`. |
| `adapter_files` | vendor adapter metadata such as `agents/openai.yaml` | Digested like any other file. Never treated as authority. |
| `dependencies[]` | files the skill's Markdown refers to, in any directory, and Markdown links: `observed` (digested), `within-skill-tree`, `observed-pattern` (every glob match digested), `missing`, `dynamic` (a placeholder such as `<name>` or `$VAR`), `pattern-without-match`, `outside-repository` (absolute or home path, never digested), `directory-not-digested`, `refused-path-escape`, `refused-symlink`. A word with a slash and a placeholder or glob is always recorded, as is a bare glob such as `*.sh`. `$CLAUDE_PROJECT_DIR` and `$CLAUDE_SKILL_DIR`, with or without braces, resolve like any path. | Anything not observed stays non-observed and is never treated as unused. |
| `embedded_commands[]` | commands Claude Code runs while it loads the skill: `` !`cmd` `` and ```` ```! ```` blocks | Recorded as written; what they do is not analysed. |
| `package` | for a skill under a directory with a `.claude-plugin` or `.codex-plugin` `plugin.json`: every other file in it except git data, the marketplace entries that name it, and `additions`. Additions are everything except `README.md`, `LICENSE` and a manifest holding only descriptive keys, none executable or a link, plus what a marketplace entry adds (below). | `null` when no manifest is found. |
| `dependency_coverage` | whether every declared path reference resolved, plus the dependency classes this tool cannot discover (executables, transitive imports, environment and credentials, network/MCP endpoints, references the text reader does not recognise) | Classes it cannot discover are always `unknown`. |
| `load_paths[]` | repository links or copies such as `.claude/skills/<name>`: kind, symlink target, `resolves_to_skill`, and a `tree_sha256` for a directory copy | `observation: source-link-only`. A link that escapes the repository is refused. A copy that contains a symlink or a non-regular file is `refused-unsafe-copy`. A copy resolves to the skill only when its digest equals the canonical tree. |
| `provider_load_coverage` | `skill-tool`, `native-slash`, `preloaded`, `codex` (the #2488 coverage design) | Always `unknown` here. Only native observations, such as the session binding's `skill_coverage`, can change it. |
| `provenance` | publisher, trust class | `unknown` unless the caller passes `--owner-record` (`agentops-skill-boundary-owner-record/v1`: `skill`, `publisher`, `trust_class`, `recorded_by`), a file outside the skill and its package. Information only; it never changes a decision. |
| `host_execution_policy` | not recorded | The policy and its revision belong to the grant, not to distribution metadata. |

**Outside paths.** When an absolute or home path ends like a repository file,
that file is also digested (`repository-suffix`), so its change denies even if
the grant lists the path. This does not apply to `$VAR/…` paths other than the
two above, or to outside directories and globs; those are listed as unverified
only.

**Marketplace entries.** An entry can set
[any `plugin.json` field](https://code.claude.com/docs/en/plugins/marketplace-reference#plugin-entries),
including `hooks`, `commands` and `mcpServers`, and `dependencies`. The
inventory reads `.claude-plugin/marketplace.json` in the package directory and
above it, within the repository. For an entry whose `source` is that directory,
any key other than `name`, `source`, `description`, `version`, `author`,
`homepage`, `repository`, `license`, `keywords`, `category`, `tags`,
`displayName` and `metadata` is an addition. So is a marketplace file that cannot
be read, and any entry whose source cannot be resolved from the tree: a source
object (`github`, `url`, `npm` and so on), a path with `..`, or a bare name
without `metadata.pluginRoot`.

## 2. Inheritance rule

A grant (`agentops-skill-boundary-grant/v1`) holds `host_policy_ref`,
`host_policy_revision`, `granted_by`, the exact inventory that was approved
and these optional lists of exceptions: `accepted_dynamic_references`,
`accepted_outside_references`, `accepted_commands`, `accepted_unknown_classes`,
and `package_directory`.
`compare --grant <file> --current <inventory>|--skill-dir <dir>` returns
`inherit: true` only when none of these denials apply. The exit code is 0 when
the skill inherits, 2 when it is denied and 1 when an input is malformed.

`--skill-dir` is the authoritative mode, because it inventories the tree at
the moment of comparison. `--current <file>` trusts the inventory it is given:
the only check is that its `tree_sha256` matches its own `files[]`, so it is
for re-checking recorded reports, not for admitting a skill.

The baseline in the grant must name a known origin and revision and a clean
skill tree, or the grant is malformed. Bytes that no revision attests cannot
be the baseline for later inheritance.

- **Changed bytes:** a file is added, removed or changed, or its mode changes
  (`file-*`); a dependency's digest changes (`dependency-bytes-changed`); or a
  dependency reference is added or removed.
- **Unverified content:** a dependency is missing, refused or a directory.
  Unparsed frontmatter is denied too. A `dynamic` reference, a pattern that
  matches nothing and an outside path pass only when the grant lists that exact
  string and the prior inventory held it; the result names each under
  `accepted_unverified_references`. A pattern with matches needs no listing:
  a changed, added or removed match denies, listed or not.
- **Embedded commands:** denied unless the grant lists the exact command.
- **Unknown dependency classes:** each of the five is denied unless the grant
  names it in `accepted_unknown_classes`. An accepted class stays `unknown` in
  the result. A grant written without this list inherits nothing.
- **Missing or changed origin:** the origin or revision is unknown, the
  origin has changed, or the skill tree is not clean.
- **Transitive closure unknown:** the skill references files outside its own
  tree, and either the revision has changed or the repository is not clean.
  Identical bytes at a different revision inherit only when the skill has no
  references outside its own directory.
- **Load paths:** a granted load path is removed or now `absent`; its kind,
  symlink target or copy digest changes; a load path is added; or any current
  load path does not resolve to the canonical skill. If a link is retargeted
  or a copy diverges, the harness would load different bytes under the
  granted name.
- **Package:** anything beside a packaged skill that changes after the grant
  denies. Moving from a plain directory into a package is step 5 below. A
  symlink in the package always denies unless it resolves to the skill, because
  the inventory records only the link text and not what it points at. A
  marketplace file that is a link or cannot be read always denies too.
- **Permission metadata:** any added, removed or changed non-inert
  frontmatter key, including keys this tool does not recognise. The tool
  cannot tell widening from narrowing, so every change counts as possible
  widening.
- **Identity:** the skill name is unknown or has changed, or the skill
  directory has moved, except into the package the grant names (step 5).

Metadata never grants authority. A successful comparison passes on only the
grant's host policy reference. `allowed-tools` or adapter fields in the skill
add nothing, and changing them removes inheritance. A tampered grant is
malformed input: an inventory whose `tree_sha256` does not match its files,
or whose `qualification_status` was raised.

## 3. Onboarding checklist for a skill or a native provider package

1. Inventory the canonical source directory, not a link to it. Pass each
   harness load location as `--load-path`.
2. Resolve every `missing`, `refused-*` and `directory-not-digested`
   dependency, or remove the reference. Make each `dynamic` reference
   concrete, or have the host-policy owner list it in the grant as runtime
   data.
3. Record the required environment, tools and endpoints by name only. Never
   embed credentials in a skill, an adapter file or a grant.
4. The host-policy owner writes the grant with its own policy reference and
   revision. A skill's frontmatter, adapter file or package manifest is never
   the grant.
5. Native provider packaging (a Claude plugin or skill bundle, a Codex
   `agents/openai.yaml` and similar) is an adapter over the same canonical
   bytes. When a native package replaces the adapter, the owner names its
   directory in the grant's `package_directory`, and you inventory the skill
   inside the package and compare. It inherits only if the skill bytes,
   metadata and dependencies match, the package has no `additions`, and every
   remaining load path loads the same bytes. The old load links may be removed.
   Otherwise it is onboarded fresh. With references outside the skill, the
   package must be in the granted revision, because a new revision denies. The
   launch check stops once on the move (old location dropped, new one added) and
   compares the package in the repository afterwards.
   Example:
   `scripts/tests/fixtures/skill-package/workflow-artifact-capture` (under test
   fixtures, where no harness loads it and CI runs its tests). Package install,
   OAuth consent and directory approval are separate decisions (#2639). None of
   them is a grant.
6. Live load evidence comes from native observation (#2481 Skill tool, #2488
   native slash). Until that evidence exists, `provider_load_coverage` stays
   `unknown`, and nobody claims the skill is loaded or unused.
7. `compare` runs before launch on the paths below. It has to: Claude Code
   loaded changed bytes without a question and honoured `allowed-tools` in
   frontmatter ([observed 2026-12-24](verification/2026-12-24-w41-investigations.md)).
   Withhold a whole tool that a session must never use. A rule that matches the
   text of a command is not a barrier: the same effect has other spellings.

### At launch

`scripts/launch_skills.py` runs `compare` before these start a worker:
`agentops dispatch run`, `handoff_codex.py launch` and the scheduled sessions of
`session_mechanization_trigger.py`. The first keeps the result in its record, the
other two print it.

Nothing else is covered: a session someone opens by hand, a subagent inside a
session, `handoff_codex.py consult` (it resumes a parked thread read-only), the
sessions of `resume_rehearsal.py` (invented repositories in a container), and an
OpenCode inbox successor (it can run two `sprintctl` commands and nothing else).

- **Reviewed version:** the merge base of the branch and the remote default
  branch, checked out into a temporary directory. Merging a skill there is what
  grants it. The skill's own references, commands and unknown classes count as
  accepted in that version. `--skills-base` names another one, and the record says
  so under `base`; with `--skills-base HEAD` every committed change passes.
- **Compared**, from the working directory up to the repository root: every
  `SKILL.md` under `.claude/skills`, `.agents/skills`, `.codex/skills` and
  `.opencode/skills` (or `skill`); every `SKILL.md` under the `skills` directory of
  a plugin package below the repository root that git lists (see **Not compared**);
  single `.md` files directly in the directories above, which OpenCode loads; `.claude/commands` and `.opencode/commands` (or `command`); the
  `skills` entry of `opencode.json` or `.jsonc` and the directories it names; and a
  skill that the prompt names by path. Links are followed.
- **Stops:** a skill that is new or gone; an edited or removed file in a directory,
  behind a link or under a pattern (`tools/*`) that a skill refers to; an
  `opencode.json` that is not JSON; every other denial of `compare` that
  the reviewed version does not already have; and a failure to compare. Where git
  finds no repository, broken or refused repositories included, there is nothing to
  compare with: skill directories stop as having no reviewed version, and plugin
  packages are not seen.
- **Starts, and is listed as `unverified` with the reason:**
  - an unchanged skill that refers to files outside its directory, on a new commit
    or beside uncommitted work. What those files use in turn is unknown. The grant
    does not inherit there; the launch passes on no permission because of it.
  - a **new** file in a directory that a skill refers to, or that whole directory. Skills also name the
    directories they write to, and stopping there would stop normal work. So a
    skill that says "run the scripts in `tools/`" starts beside a new script.
  - a reference that now meets a file ignored by the reviewed ignore rules or this
    clone's `.git/info/exclude`, such as `.envrc`.
  - one more link to a reviewed, unchanged skill of the same name.
  - a single file, because what it refers to is not followed; and addresses or
    outside directories in `opencode.json`, and links that leave the repository.
- **File modes** count unless the repository sets `core.fileMode=false`.
- **Not compared:** installed skills, plugins and hooks of the host and the user
  profile, and skill directories above the repository root, which OpenCode also
  loads. They have no reviewed version in the repository. A plugin package at the
  repository root is not compared as a package, because that would cover every file
  of the repository. An installed copy of a repository package is a copy of the host:
  the check compares the repository's package, not the installed one. Also not seen:
  a new package that git ignores, a package inside a submodule, and skill
  directories that a `plugin.json` names with its own `skills` paths.
- **Edits it can miss**, all through a link: a file under a pattern that goes on
  after the star (`t/*/x.sh`, where the star matches a linked directory); a command
  or single-file skill linked by an absolute path into the checkout; and a link whose
  target goes through another link and then `..`.
- **Not a defence against the worker itself:** someone who can move the
  repository's remote-tracking branch, edit its git configuration, or change a
  skill between the check and the start, gets past it.

Measured on 25 December 2026 over the 224 worktrees of three repositories that
could be checked, on a busy workstation: 221 would start and 3 would stop, one
for edited skills and two for a changed file that a skill refers to. The check
took 0.4 to 0.7 seconds at the median, by repository, and 1.4 at most; the first
one after a while took up to 2.9. Without skills it takes 0.01
seconds. Of 72 main checkouts one would stop, for a local skill that was never
merged.

## 4. Retirement rules

- Retire a grant when its inventory no longer matches. Do not edit the
  recorded inventory to match new bytes. Re-inventory and grant again.
- Retire a skill by removing its load-path links and canonical directory in
  the same change. A link left pointing at a removed or different source
  appears with `resolves_to_skill: false` and must be removed.
- Do not reuse a retired skill's grant for a successor that has the same name
  or directory. The successor goes through onboarding from scratch (O06:
  successor identity must not inherit authority).
- Retiring a vendor adapter, for example when native packaging replaces it,
  changes the file set, so the existing grant no longer matches. The
  replacement is onboarded under step 5.
- Retirement needs no global registry, compiled profile or retirement of the
  dispatch manifest (W41-R4 non-goals).

## 5. Ambiguities and the stricter readings chosen

- W41-R4 names `skills/recording-acceptance/SKILL.md`. On 2026-11-06 it does
  not exist in this repository or in the workstation skill directories, so
  the recorded evidence substitutes `workflow-artifact-capture`. The reason
  is in the evidence file.
- "Permission-widening" has no defined order across harness keys. Any change
  to a non-inert or unrecognised key denies inheritance.
- A new revision with identical bytes is not mentioned in W41-R4. It denies
  inheritance whenever the skill references files outside its own tree,
  because the transitive dependencies of those files are not digested.
- Synced skills resolve their references in the consuming repository. A
  dependency inventory is therefore valid only for the repository it was run
  in.

## 6. Evidence and limits

`docs/plans/agentops/evidence/2026-12-26-ao-k04-workflow-artifact-capture-inventory.json`
records one real run. Its publisher and trust class are derived from repository
facts, not attested by the repository owner; the example's required environment,
tools and endpoints are written by hand (the older files beside it are history). It is a
source-only observation: there is no live provider-load proof (the load
observations are fixture sessions with a scripted model), no owner qualification and
no actual grant. Tests:
`scripts/tests/test_skill_boundary.py`.

The example cannot inherit in this repository: `docs/README.md` and
`.agents/handoffs/` are missing, `.agents/sessions/` and `docs/training/` are
directories, and `docs/notes/*.md` matches nothing.

The 2026-12-24 fixture observed Claude Code's Skill tool loading this skill from
a project directory, and a different fixture skill from a plugin package. The
[2026-12-26 fixture](verification/2026-12-24-w41-investigations.md#load-paths-and-native-package-2026-12-26)
observed a slash command, a preloaded skill and Codex, and replaced one skill's
load link with a plugin package. These are observations of fixture sessions; the
inventory's `provider_load_coverage` stays `unknown`, because no inventory can
attest what a given session loaded.

Publisher and trust class of this skill are in
`docs/plans/agentops/evidence/2026-12-26-ao-k04-owner-record.json`, derived from
repository facts. `first-party-repository-reviewed` means: the canonical source is
in this repository, and merging it to the default branch is what grants it to the
launches above.

The reader of the skill text is a heuristic. What it does not recognise leaves
no entry, so `unrecognised-references` is always `unknown` and a grant inherits
only if its owner accepts that class. Accepting it means a later change to a file
the reader missed will not deny, and the result will not name that file. Examples
of what it covers:

- a file named without a slash outside the repository root, or a directory
  named without a slash;
- names with spaces, `%VAR%` and backslash paths;
- a path glued to an option (`-Ibin/x`) or to a symbol the reader does not split
  on;
- a bare glob in prose unless it starts with `*.`, and a bare placeholder such as
  `<name>.sh`.

Still unverified or unproven:

- What an accepted outside path, runtime reference, unmatched pattern or
  embedded command holds or does at run time.
- In a joined form such as `$PATH:bin/x`, only the parts that name an existing
  file are digested. `?` and `[…]` globs are not expanded.
- Files a referenced script or a skill-directory script uses.
- A plugin with no `plugin.json` (for example one defined only in a marketplace
  file) is not recognised as a package, so additions beside it are not seen.
  Codex marketplace files are not read.
- Other load paths and harness builds, and a native package installed in a user
  profile.
