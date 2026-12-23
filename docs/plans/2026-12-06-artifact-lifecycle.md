# Artifact lifecycle: outputs that know when they can go

Operator direction, 2026-12-06: "land more durable workflows that account for artifact
lifecycles in the future". The one-off cleanup of `/projects/dev/_artifacts` (about
500 GiB, much of it full-loop render frames and measurement rigs) is handled by a
separate session and is out of scope here. This outcome stops the next 500 GiB from
building up.

## What went wrong

- Agents write bulk outputs under `_artifacts/` with no owner, class or end date. After
  an outcome closes, nobody can tell scratch from cited evidence or release inputs.
- Measurement rigs were created as git worktrees inside `_artifacts/`. Moving or
  deleting them by hand breaks the repository's worktree metadata.
- Regenerable bulk (frames, segments, layer renders) is captured by the daily and weekly
  Btrfs snapshots of `/projects` and by the restic backup. Deleting it frees nothing
  until the snapshots age out, and it inflates the backup.
- Review records cite evidence by `_artifacts` path, so removing a directory can silently
  break a citation.
- Nothing reports a growing pile until free space crosses the capacity alarm.

## Acceptance

1. **Every new artifact set declares itself.** One command creates
   `_artifacts/<repo>/<outcome-or-topic>/` with a manifest. The manifest gives the owner
   (repo and outcome or session), a class, the creation time, and a review-by date. The
   classes are:
   - `scratch`: regenerable, deletable after the outcome closes;
   - `evidence`: cited, kept until its citations move into git or expire;
   - `release-input`: a file whose hash a release or import verifies.
   For scratch the manifest also gives the command that regenerates it, or says that it
   cannot be regenerated. Writing an artifact set without the command still works, but
   such a directory is reported as unmanaged (criterion 4).
2. **Scratch stays out of snapshots and backups.** A scratch set is created so that the
   `/projects` snapshots do not capture it (for example as a nested Btrfs subvolume) and
   the restic backup skips it (for example a `CACHEDIR.TAG` with restic's
   `--exclude-caches`, or an equivalent marker). The owner can delete it without sudo.
   A test or measurement shows a new scratch set appears in neither the next snapshot nor
   the next backup.
3. **Worktrees are not artifacts.** Rigs that need a checkout are created as registered
   worktrees under `<repo>.worktrees/`, never inside `_artifacts/`. Retiring one goes
   through `git worktree remove` (or prune), never `mv` or `rm`. The report flags any
   registered worktree found under `_artifacts/`.
4. **A report anyone can run.** A read-only command lists every artifact set with size
   (and exclusive size where Btrfs can tell), owner, class, age, review-by status,
   snapshot/backup exposure, registered worktrees inside it, and the citations found in
   git that point into it. It also lists unmanaged directories (no manifest) over a size
   threshold. Output is human-readable and JSON.
5. **Retiring keeps citations alive.**
   - A retire command deletes scratch, or archives evidence to a stated location. Its
     dry run is the default.
   - It refuses a set that holds a registered worktree, or a `release-input` whose hash
     is still referenced, unless the caller names the replacement.
   - It writes a path map (old path → new location or "deleted, regenerate with …") into
     a durable place, so cited paths still resolve to an answer.
6. **The health signal sees it.** A daily check feeds the existing maintenance-health
   record (the one `agentops estate status` reads). It raises `attention` for:
   - artifact sets past their review-by date;
   - unmanaged bulk over a threshold;
   - worktrees under `_artifacts/`;
   - scratch exposed to snapshots or backups.
   Thresholds are stated in configuration. A clean tree reports healthy.
7. **The workflow uses it.** These instructions name the command and the closeout step:
   - the dispatch and build guidance (dispatch skills, the outcome-routing practice);
   - the shared `/projects/dev/AGENTS.md` Durability section;
   - the outcome closeout template.
   At closeout, every artifact set the outcome created is retired, promoted (its evidence
   copied into git, or its release input moved to a durable home), or re-dated with a
   reason. A dispatch prompt template tells workers where artifacts and worktrees go.
8. **Existing directories are untouched.** Nothing in this outcome moves, deletes or
   re-classes an existing directory. Legacy directories appear in the report as
   unmanaged, for the cleanup session or a later retire.

## Ownership

- The coordinator writes and revises these criteria. An independent reviewer checks the
  result against them before merge.
- The implementer owns design, decomposition, the agentops CLI and tests, the guidance
  text, and the gitops-nixos change (restic flag or marker, snapshot exclusion support
  such as a mount option, the daily check). It also owns the verification of criterion 2
  on the workstation, as far as it can be done without sudo; the rest is listed for the
  operator.
- Integration: agentops through its normal PR checks. gitops-nixos through its own
  checks; the operator's next `nixos-rebuild switch` applies it.

## Escalate when

- Excluding scratch from snapshots needs a change to the snapshot layout of existing data,
  or a mount option the filesystem refuses.
- A criterion conflicts with an existing maintenance-health or estate-status contract.
- The cleanup session's work and this outcome touch the same files.

## Revisions

### 2026-12-06, coordinator, after the implementer's first report

- Criterion 5: a set holding a registered worktree is always refused; `--replacement`
  applies only to release inputs (deleting a worktree would break criterion 3).
- Criterion 5, "durable place": `_artifacts/PATH-MAP.jsonl` (snapshotted and backed up
  off-host) is accepted as the path map. The git copy for an outcome's sets is its
  closeout record's `artifact_sets`.
- Criterion 2: the snapshot and backup probe needs no operator; any agent may run it after
  the switch.
- Criterion 6, sharpened: `attention` is raised for violations that arise **after the
  rollout cutoff** (the date the check is enabled): new unmanaged directories over the
  threshold, overdue sets, worktrees registered under `_artifacts/` after the cutoff, and
  exposed scratch. Directories and worktrees that predate the cutoff are reported as
  `legacy` (sizes, worktrees and citations listed) without raising `attention`, so the
  estate gate stays meaningful while the separate cleanup proceeds. Original wording kept
  above; reason: a standing incident from pre-existing data would block the workstation's
  estate status for weeks and train readers to ignore it.
