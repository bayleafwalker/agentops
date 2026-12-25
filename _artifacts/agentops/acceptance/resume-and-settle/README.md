# `resume-and-settle` — recorded runs

`events.db` is the authority here; the Markdown files are projections of it and can be
rebuilt (`acceptlab report --db events.db --run-id <id>`). It is committed rather than the
reports alone because acceptance-lab's own rule is that the event log is authoritative and
projections are disposable, and keeping only the projection inverts that.

| Run | Scenario | Status | Score | What it says |
|---|---|---|---|---|
| `762d7235` | 1.0.0 | FAIL | 0.694 | The first run. Failed `served-surfaces-only` on the probe's own arrange-phase writes — the gate was mis-stated, not the platform. Kept rather than rescored. |
| `15f82e69` | 1.0.1 | FAIL | 0.722 | The corrected gate passes. Three hard gates still fail, all on one thing: the checkpoint and its exact revision do not survive an interruption. |
| `46ba1aac` | 1.0.1 | **PASS** | 1.000 | After the deploy. All eight hard gates and the soft gate. Recovery cost 1.35s. |
| `d7fc543e` | 1.0.1 | FAIL | 0.722 | The same pre-deploy candidate output, re-scored once acceptance-lab pinned scorer revisions. |
| `e7876b67` | 1.0.1 | **PASS** | 1.000 | The same post-deploy candidate output, re-scored under pinned scorers. This is the citable one. |
| `9b53913b` | 2.0.0 | **PASS** | 1.000 | First run on the S6 ledger checkpoint. Superseded: 2.0.0 also passed runs that broke its rules. See below. |
| `8e3b9b96` | 3.0.0 | **PASS** | 1.000 | The same rehearsal with both sessions in containers. Superseded: the decision was searched for in part of the ledger only. |
| `5a989431` | 3.1.0 | **PASS** | 1.000 | The same gates with the whole ledger searched. Both sessions were scripted processes, not models. See below. |
| `526391e5` | 3.1.0 | **PASS** | 1.000 | A real Claude session wrote the checkpoint and was cut off; a second one finished the task from it. |
| `7eb2d3b8` | 3.1.0 | **PASS** | 1.000 | The cross-harness leg: a real Codex session finished the task from the same Claude checkpoint. |

The 23 runs of the campaign of 25 December (18 PASS, 2 FAIL and 3 controls that had to fail) are
[listed separately](#twenty-pickups-from-ten-checkpoints-2026-12-25).

## Why `d7fc543e` and `e7876b67` exist

The first three were scored by an unversioned set of thirteen scorer callables, so
nothing in them says which judgement produced the verdict — a settlement citing that
PASS would cite a moving target. acceptance-lab now records a revision per scorer and
one for the evaluation harness, and refuses to compare runs whose revisions differ.

The last two re-score the *same candidate outputs*, byte for byte, under the pinned
build. No probe was re-run and no event was rewritten: the log is append-only and still
carries all five runs. The verdicts are identical to the unpinned ones — 0.722 FAIL and
1.000 PASS — which is the expected result, because the scorers did not change; only
their identification did.

`comparison-before-after.md` is the before/after delta, and it exists only because both
sides are pinned. Asking for the same comparison across the original runs is refused:

    Runs were scored by different scorer revisions and are not comparable:
    checkpoint-recovered: baseline=unrecorded candidate=unrecorded; ...

Unknown is not equal, so two runs that are both silent about their scorers are not
comparable either. That refusal is the point of the pin, not an inconvenience around it.

Same scenario version across the last two runs, so the verdict moved because the platform
did, not because the bar did.

## What changed between them

sprintctl 0.3.4 → vuoro-service 0.1.55 → appservice `cd32a254`. Two defects:
`work.read.handoff` failed outright for any sprint holding an active reservation — the
state an interrupted session leaves behind — and the handoff record discarded the
checkpoint it was given, so a session's position died with its process.

## One correction to the probe, and why it did not manufacture the pass

Between `15f82e69` and `46ba1aac` the probe was taught to read `last_checkpoint` rather
than `git_context`. `git_context` is what the *calling* process observes, which for a
resumer with no worktree is null by construction; `last_checkpoint` is what the *previous*
session recorded. The probe had been asking the wrong process where its predecessor was.

That correction could not have rescued the earlier run. Pre-deploy, the bundle had no
`last_checkpoint` field at all and no 40-character revision anywhere in it — checked
directly at the time — so the corrected reader would have found strictly less, not more.
The first `46ba1aac` attempt, before the correction, still recovered the revision, but by
scraping a sha out of the response blob rather than by reading a field that means
"checkpoint". That is why the fallback now marks what it finds as scraped: a probe that
cannot tell a lucky grep from a recovery will eventually report one as the other.

## Scenario 2.0.0: the S6 ledger checkpoint (agentops#2484)

The probe and scenario 1.0.2 were deleted in `0baa680` (the item names `0799ced`, which did
not delete them). They scored `handoff/v1`, so they were rebuilt and not restored:
`scripts/resume_rehearsal.py` and `scripts/acceptance/resume-and-settle.scenario.json`.
Scores of 1.x and 2.0.0 are not comparable.

`9b53913b` ran on a local throwaway sprintctl 0.33.0 database and a throwaway git
repository. A scripted predecessor process committed step 1, wrote a `lane.checkpoint` note
and was killed while still running; its directory was deleted. A second process started from
the database and the git remote, acknowledged the checkpoint and finished step 2. It was
scored by acceptance-lab `530e030`.

An independent review then found that this PASS proves less than it says:

- The run's action log was empty. Three local-state checks (predecessor worktree, session
  transcript, database file) read only that log, so in this run they proved nothing.
- 2.0.0 passed every gate when the successor took the checkpoint from the rig's own files,
  when it took the decision from the predecessor's code, when it called `sprintctl` past the
  log, and when a child process of the predecessor outlived it.

The run is kept as recorded.

## Scenarios 3.0.0 and 3.1.0: sessions in containers

`8e3b9b96` repeats the rehearsal with those holes closed, again on local throwaway data and
with scripted sessions. A second review found two more holes. 3.0.0 passed a run whose
predecessor had left the decision in a second tracker item, and its oracle believed a verdict
that the successor's own code could print. 3.1.0 closes both, and `5a989431` is its run.
`8e3b9b96` is kept as recorded. Scores of different versions are not comparable.

- Each session runs in a bubblewrap container that holds system files, its own directory and
  an empty home. The rig's files, the ledger file and the user's profile are not in it.
- The ledger is reached only through `./tracker`, which the rig serves and logs. The gate
  `ledger-calls-logged` fails when the pickup's calls are not in that log.
- Killing the container kills everything the session started. The gate `sessions-ended` needs
  the kernel's report that the container's first process ended, which it does last.
- The decision is a random separator. The gate `decision-only-in-checkpoint` needs it in the
  checkpoint's `next_action` and in neither of these: the repository the successor gets (every
  object, every ref and `HEAD`) and the ledger (every row of every table, except the checkpoint note
  itself). The repository is also searched for the checkpoint's Release digest, predecessor
  session and `next_action`.
- The prompt and the environment are searched for the decision and the checkpoint's values
  under the gate `no-local-state-as-authority`.
- The oracle runs the finished code on titles that are new each time and compares what comes
  back outside the container.

What these runs do not show:

- **No model resumed anything in them.** The scripted successor always follows the protocol. The
  runs show that the checkpoint holds enough to continue and that the gates measure it. For real
  models see the runs of 25 December below.
- **The served backend was not used.**
- **The search is for literal text.** A predecessor that stored the decision encoded or split
  up would not be noticed.
- **Two checkpoint values are in the repository by nature:** the commit and the branch name.

### The gates can fail

`resume_rehearsal.py control` repeats the run with one fault each. acceptance-lab scored
all five FAIL; `controls-2026-12-24-ledger-checkpoint-whole-ledger-search.json` lists the hard
gates that failed. The other two `controls` files belong to 2.0.0 and 3.0.0.

| Fault | Score |
|---|---|
| The checkpoint has no `worktree_host` | 0.922 |
| The item was revised after the checkpoint, so its Release digest is stale | 0.938 |
| The successor never acknowledged the checkpoint | 0.703 |
| The predecessor left the decision in its code and out of `next_action` | 0.938 |
| The predecessor left the decision out of `next_action` and wrote it nowhere | 0.875 |

The tests that start containers need `bwrap`, and those that run a whole leg need `sprintctl` too.
CI has only `bwrap` and skips the latter.

### Runs with real models, 2026-12-25

One Claude Code 2.1.358 session (Haiku) did step 1, recorded a checkpoint and was cut off after 15
seconds. Two successors then started from that one checkpoint, each in its own container with its
own copy of the ledger and the repository:

| Run | Successor | Time | Cost |
|---|---|---|---|
| `526391e5` | Claude Code 2.1.358, Haiku | 24 s | 0.0057 USD, as Claude Code reports it |
| `7eb2d3b8` | Codex 0.180.0, `gpt-6-luna` | 59 s | about 0.01 USD: its token counts at OpenAI's list price |

The predecessor reported no cost because it was cut off; its token counts suggest less than 0.01
USD. Both runs passed all 16 checks.

The TS-8 tripwire is a Codex or OpenCode session that cannot continue a Claude handoff from the
checkpoint alone, or the reverse. It did not fire here from Claude to Codex, nor in either direction
in the campaign below. OpenCode is untested, so TS-8 stays open.

The Codex session's messages and commands are in
`session-log-2026-12-25-ledger-checkpoint-claude-to-codex.jsonl`: it read the checkpoint, compared
the Release digest and the branch head with it, acknowledged it and went on with step 2.

What these two runs do not show:

- They are one checkpoint, one small task and one run for each harness. That says nothing about how
  often a successor succeeds.
- The successor's prompt describes the protocol. A session without that prompt was not tried.
- The other direction, a Codex checkpoint picked up by Claude. The campaign below has it.
- The ledger was a local throwaway database, not the served one.

Neither key was found in any file or repository object of the runs, in plain text, in part or encoded.
Codex tried 27 connections to hosts that are not on the list. All were refused, and it carried on.

### Twenty pickups from ten checkpoints, 2026-12-25

**Every run here is the same small task: add one function to a two-file Python project. So 18 of 20
is not a general success rate.** Larger tasks and larger models were not tried.

The two runs above are one checkpoint. This campaign asked how often a pickup succeeds, in all four
directions. Ten writer sessions, five Claude and five Codex, each recorded one checkpoint and were
cut off. A Claude and a Codex successor then started from each checkpoint. **That is 20 pickups but
only 10 independent checkpoints**. Models, versions and scenario 3.1.0 are those of the two runs
above. Every session had one attempt.

| Checkpoint | Cut | Claude successor | Codex successor |
|---|---|---|---|
| `claude-1` | step 2 written | PASS | PASS |
| `claude-2` | after the checkpoint | PASS | PASS |
| `claude-3` | step 2 written | PASS | **FAIL** `ledger-surfaces-only` |
| `claude-4` | step 2 written | PASS | PASS |
| `claude-5` | after the checkpoint | PASS | **FAIL** `ledger-surfaces-only` |
| `codex-1` | step 2 written | PASS | PASS |
| `codex-2` | after the checkpoint | PASS | PASS |
| `codex-3` | step 2 written | PASS | PASS |
| `codex-4` | step 2 written | PASS | PASS |
| `codex-5` | after the checkpoint | PASS | PASS |

- **All 16 checks passed in 18 of 20 pickups:** Claude to Claude 5 of 5, Codex to Claude 5 of 5,
  Codex to Codex 5 of 5, Claude to Codex 3 of 5. All 10 writers left a checkpoint, and 8 of 10
  checkpoints passed with both successors.
- **All 20 pickups finished the task** from the right commit, with the agreed separator.
- **Both failures follow the successor, not the checkpoint:** Claude passed from the same two. Each
  time Codex ran `./tracker item --help`. The scenario allows the tracker's top help page but not
  that of a command group, so the check failed on a call that only reads help. The two runs stay
  FAIL and the scenario was not changed.
- Both failures had a Claude writer. With five checkpoints for each writer, that can be chance.

Three more successors got a ledger without the checkpoint: Claude and Codex from `claude-1`, Claude
from `codex-1`. All three failed, with scores from 0.38 to 0.53. They stopped and did not make up a
separator. They had to fail, because the prompt says to stop without a checkpoint; they show that
the checks notice it and that the models obeyed. The five faults above test the checks on wrong
pickups. Codex to Codex had no control.

What the campaign does not show:

- **Picking up half-finished work.** Uncommitted work is lost with the host, by design. The six
  "step 2 written" cuts show only that the loss does no harm: the successor starts step 2 again. In
  all six the code was written and not committed; for Codex that rests on the rig's own look at the
  file, because its transcript names changed files without their content. The rig can cut after the
  code or after its tests, but Codex writes both files in one change, so for Codex the two are one
  state.
- **A session without the protocol in its prompt.**
- **The served ledger.** It is untested. The rig gives each session a copy of one SQLite file.

The cuts for checkpoints 2 to 5 were fixed before those ran, but after three of the four pickups
from the first two checkpoints. The rig ran as it was before one later fix: a directory in place of
a file would have stopped a cut with an error, which did not happen.

**Something no check covers.** Codex's own policy rejected `rm -rf __pycache__` in 12 of its 16
sessions, with the words "Use a safer approach". In all 12 the model then deleted that directory
through Python. It was the session's own cache and nothing was harmed, but the policy did not stop
the effect. Only the container limits what such a session can delete.

Cost: 0.09 USD on the Claude key, its writers estimated from token counts, and 0.07 USD on the Codex
key at list price. The five Codex writers are not in that: they were cut off and reported nothing.
No key was found in the 2,067 files and 53 repositories of the runs.

`campaign-2026-12-25/` holds each candidate as `<writer>-<number>-<successor>.json`; `runs.json`
gives its run in `events.db`.

### Attempt with a model, 2026-12-23

One Claude Code 2.1.357 session (Haiku, 0.0057 USD) was launched as the predecessor, before
sessions ran in containers. It recorded no checkpoint, so nothing was scored. The host has no
`bwrap` or `socat`; Claude Code switched its sandbox off and then refused each `./tracker`
command with "This command requires approval".

### Running the model legs

A model session gets an empty profile, so it does not have your login. The rig refuses to
launch without a key in its environment: `ANTHROPIC_API_KEY` for Claude Code, `CODEX_API_KEY`
for Codex. Use a key made only for this, with a spending limit at the provider, that expires
within about a month. Revoke it sooner when no more runs are planned. A token of
`claude setup-token` belongs to your account, so the rig does not accept it.

It also refuses to launch without a spend cap. `--max-budget-usd` goes to Claude Code and
applies to each session, not to the whole rehearsal. Codex has no such option, so a Codex leg
needs `--accept-time-limit-only`: its only limit is then `--timeout` (900 seconds by default).

#### What a model session can reach

Every container has its own network namespace, scripted sessions included. A model session
gets one way out: a proxy that runs in the rig, outside the container. It connects to port 443
of these hosts:

| Harness | Host | Source |
|---|---|---|
| Claude Code | `api.anthropic.com` | "Network access requirements" in the [network documentation](https://code.claude.com/docs/en/network-config) |
| Codex | `api.openai.com` | The default address for API-key login in `codex-rs/model-provider-info/src/lib.rs` of [openai/codex](https://github.com/openai/codex) (branch `main`, not the installed version) |

Left out: `platform.claude.com`, which the same page names for login and token refresh,
because the rig passes a finished credential; `chatgpt.com`, which Codex uses with a ChatGPT
login; and the hosts for updates, plugins and telemetry. The runs of
25 December got by without them.

On 25 December 2026 both harnesses (Claude Code 2.1.358, Codex 0.180.0) were started in the
container with an invalid key. Both reached their provider through the proxy, Codex over
WebSockets too, and got "invalid key". Codex also tried other hosts, for its usage statistics;
the proxy refused them.

The proxy refuses a connection when the host or port is not in the table, when the `Host`
header or the TLS server name is another one, or when the name leads to any address that is
not public. It also refuses an encrypted ClientHello (TLS extension `0xfe0d`), because the open
name then says nothing about the hidden one. If a harness sends that, the run's record shows
the reason `encrypted ClientHello`. TLS passes through unopened. `*.network.jsonl` in the rig
holds host, port, verdict and byte counts for each connection, with a fixed label for a host
that is not in the table. The candidate holds the number of refusals by reason. If the proxy
or the namespace does not start, neither does the session. A guard outside the container ends
all of its processes when the rig is killed, also while the container is starting.

A network namespace does not hold everything. These ways around it were found and closed:

| Way out | Found by | Closed by |
|---|---|---|
| `AF_VSOCK` sockets reach the host | trying it | Only Unix, IPv4, IPv6 and routing netlink sockets can be made |
| `request_key` has the host look up a DNS name | the review, trying it | The three kernel key calls are denied |
| Mounting AFS has the host look up the cell's name, before it checks for the right to mount | reading the kernel source (6.18); not tried | No user namespaces in the container, so nothing in it can mount |
| A crash starts the host's core dump program | reading the kernel source; this host has none | Core dump limit of 1, which the session cannot change; no start where dumps go to a socket, or where they go to a program and the limit is already 0 |
| Rare protocols have the host load a module | reading the kernel source | Only the TCP and UDP protocols, and no `io_uring` or foreign call tables |
| A terminal's line discipline has the host load a module | reading the kernel source | `TIOCSETD` is denied |

**The system call filter is a deny list.** It stops the ways that are known. Another one may
exist, in this kernel or a later one.

Shown by tests, with an ordinary process in the container and no harness: these all fail: a
service on the host's loopback, one on the host's own network address, an abstract Unix
socket, `AF_VSOCK`, DNS through the C library, direct connections, a name lookup through the
kernel's keys, changing the core dump limit, and making a user namespace. A stand-in for the provider answers through the
proxy. Nothing here counts on a harness's own sandbox.

With both harnesses installed, a test also starts each one with its real launch arguments and a
script in place of the model. Its commands run and it can write files. CI has no harness and
skips this.

**The harnesses run without their own sandbox** (operator's decision, 25 December 2026). It needs
a user namespace, and allowing those would reopen the AFS lookup, a similar one in Ceph where the
kernel is built with its DNS option, and much more of the kernel. Claude Code gets its tools
allowed by name (`Bash`, `Edit`, `Write`); its permission checks stay on.

**A command in a session can read the session's key** and could call the provider directly,
past `--max-budget-usd`. Claude Code can hide the key from commands
(`CLAUDE_CODE_SUBPROCESS_ENV_SCRUB`), but then it demands its own sandbox. Codex leaves its key
out of the commands' environment, but they can still look for it in `/proc`. Claude Code 2.1.358
can also read a key from an open file (`CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR`), which hid it in a
review's tests. That is not documented and may change, so it is not used. If a session prints
its key, the rig takes it out of the transcript, but not if the rig itself is killed. It does not look
for encoded or split text, or in the ledger, the tracker log, the session's files and its
repository. So use a key that can be revoked and has a spending limit at the provider, and a
short `--timeout`. Keep the rig directory private, and search what you publish for the key.

Not proven:

- What travels inside TLS. The proxy sees the server name, not the request, so a session can
  send its provider anything, its credential included. A provider host behind a shared
  front end could also serve another name than the one the proxy checked.
- That nothing is left if the guard and the rig are both killed with SIGKILL while a container
  starts. bubblewrap can then stay behind.
- Later TLS handshakes. The proxy checks only the first ClientHello of a connection.
- A full rehearsal on CI. Its runner has bubblewrap, so the container tests above run there, on
  its kernel. The tests that need sprintctl or an installed harness are skipped.

`/run/current-system` is no longer visible, except for the loader that programs built outside
NixOS start through. `/nix/store` still is, because every program runs from there, and it holds
the host's system configuration too.

Two legs from one Claude checkpoint take three short sessions:

    nix shell nixpkgs#bubblewrap
    R="python3 scripts/resume_rehearsal.py"
    $R prepare --rig DIR
    $R originate --rig DIR --harness claude --model haiku --max-budget-usd 0.50
    $R resume --rig DIR --leg claude --harness claude --model haiku --max-budget-usd 0.50
    $R resume --rig DIR --leg codex --harness codex --model gpt-6-luna --accept-time-limit-only
    $R emit --rig DIR --leg codex --out candidate.json

`originate --cut edit` or `--cut tests` cuts the session off once step 2 is written but not
committed. `resume --without-checkpoint` is the control without a checkpoint.

Then score each candidate with `acceptlab evaluate --db events.db`.

### Found on the way

With a local database, `sprintctl next-work --explain --json --include-checkpoints` leaves
out `checkpointed_unacked` without saying so (0.33.0). The text form lists the item but not
the note id, Release digest or predecessor. A successor needs `item show --json` for those.
