# Workbench: start, find and end agent threads

`agentops workbench` treats the thread, not the terminal window, as the unit of
work. It reads the session stores Codex, Claude Code and OpenCode already keep,
lists the threads newest activity first, and reopens them in kitty in their
folders, already resumed. It owns no agent behaviour. The one thing it records is
which threads had a window, so that a day can be picked up where it ended.
What a window is doing (working, needs you, done, parked) belongs to agent-glow in
gitops-nixos; workbench reads it from there.

```bash
agentops workbench menu                 # everything below, in one rofi menu
agentops workbench resume               # reopen the last desktop session's windows
agentops workbench new                  # pick a folder, then a tool
agentops workbench wrap                 # close the agent windows that are done
agentops workbench list                 # last 7 days, newest first
agentops workbench list --days 30 --json
agentops workbench fleet --host devbox --json
agentops workbench open codex:<id>      # focus its window, or kitty ... codex resume <id>
agentops workbench pick                 # rofi menu of the list, opens the choice
```

`--dry-run` prints what would be started or closed.

## A day

- **Resume.** Threads that had a window in the last 45 minutes of the previous
  desktop session (one Hyprland run) are ticked, except those wrapped up; the
  others of that session are listed unticked. Enter on a row toggles it, Enter on
  the first row opens the ticked ones, each on the workspace it was on, without
  taking the focus. `--all` skips the menu. If nothing was resumed in the last
  session (a crash, a short start), the ones before it count too, up to three.
  Codex terminal threads used since that session started, but without a window on
  record, are listed last and unticked ("no window on record", at most eight).
- **New.** Folders of the last 30 days' threads, most used first, then the other
  repositories next to them. A typed path works too.
- **Wrap up.** Lists every agent window with its state. Only those whose agent
  reported `done`, with nothing left running and no uncommitted changes in its
  folder, are ticked. Each is checked again right before it is closed: one that
  went back to work, needs you or holds something else by then stays open, as does
  a window with other tabs or panes. Closing ends the agent; its thread stays
  in its store and can be reopened.
- **Save** is what makes resume work. A user timer in gitops-nixos runs it every
  minute. Records: `~/.local/state/agentops/workbench/`, the last 14 sessions.

A window is matched to its thread by what its hooks reported
(`$XDG_RUNTIME_DIR/agent-glow-windows.json`), else by the process under it:
`~/.claude/sessions/<pid>.json`, or the id in `opencode --session <id>`. An OpenCode
window started fresh, without hooks, is not matched, so it is neither saved nor focused.

### Codex windows

Since 0.180 the Codex terminal program is only a client; the threads run in a
detached daemon, whose hooks see no window. A Codex window is therefore matched by
its title, `<thread name> | <folder>`, among the threads that are loaded: the lock
files (`~/.codex/thread-writer-locks/`) held open by the daemon, or by the client
itself with `--no-daemon`. This follows `/new`, `/resume` and a rename. A side chat
counts as the thread it belongs to. The id on the command line is used only if no
loaded threads can be seen, and only if the title does not contradict it.

- **Two loaded threads with the same name and folder** cannot be told apart. No
  thread is chosen for such a window: the menu gets a `?` row (Enter focuses the
  window), `list` says so on stderr, `presence` reports null for these threads, and the
  next resume lists them unticked, without a workspace if the windows were on
  different ones. `/rename` in one of them settles it within a
  minute. `/fork` causes this too, as a fork keeps the name; it ends when Codex
  unloads the thread that is no longer shown.
- **A window without a message** has nothing to resume and is not saved.
- **Another `[tui].terminal_title`** than the default, without the thread name and the
  folder, cannot be matched; the `?` row says that the title names no open thread.
- `wrap` lists matched windows only. It never ticks a Codex window that runs through
  the daemon, because no report says `done`.

## What it reads

| Tool | Store | Resume command |
|---|---|---|
| codex | `threads` table of the newest `~/.codex/state_*.sqlite` (`$CODEX_HOME`); the state comes from the tail of the thread's rollout file | `codex resume <id>` |
| claude | `~/.claude/projects/*/<id>.jsonl` (`$CLAUDE_CONFIG_DIR`), head and tail of each transcript only | `claude --resume <id>` |
| opencode | `session_v2` (or the 1.x `session`) table of `~/.local/share/opencode/opencode.db` (`$XDG_DATA_HOME`) | `opencode --session <id>` |

The stores are read, never written. SQLite is opened `mode=ro`; if that fails
(a lock, or a WAL database in a folder it cannot write the `-shm` into) it is
read `immutable=1` with a warning, which can miss the newest writes. A store that
cannot be read is reported on stderr and the other tools are still listed. The
CLIs were checked first: `codex` has no non-interactive thread list (`resume` and
`agents` are pickers), and `opencode session list` covers one project only and
goes through the background service.

Each adapter is one function in `scripts/workbench.py` that returns `Thread`
rows; adding a tool means one adapter, one `RESUME` entry and its fixture test.

## Columns

`THREAD` is the `<tool>:<id>` key `open` takes. `ENTRY` says how the thread was
started: `cli` (a terminal; for Codex also through its daemon), `app` (the Codex app), `desktop` (the Claude desktop app),
`-side` when a Claude session was started from another session, `tui`
(OpenCode). Hidden unless `--hidden`: Codex subagent and guardian threads, side chats and
non-interactive `exec` runs, OpenCode child sessions. Hidden unless
`--archived`: threads the store marks archived (Codex, OpenCode). A folder that
no longer exists is shown as `(gone)` and left out of `pick`.

`STATE` is coarse, from the store alone:

| State | Means | Source |
|---|---|---|
| `idle` | the agent ended its last turn: your move | Codex `task_complete`, Claude `turn_duration` or an `end_turn` reply, OpenCode `succeeded` |
| `working` | a turn is open and the thread wrote something in the last 10 minutes | Codex `task_started`, Claude a prompt or tool call after the last turn end, OpenCode busy after idle |
| `stalled` | a turn is open but nothing was written for 10 minutes | the same, older |
| `interrupted` | the user stopped the last turn | Codex `turn_aborted`, Claude `[Request interrupted by user]`, OpenCode `interrupted` |
| `failed` | the last turn failed | OpenCode only |
| `unknown` | nothing to tell | no rollout, a legacy OpenCode row |
| `+ci` | a pending `agentops ci-wake` waiter will wake this thread | `$XDG_RUNTIME_DIR/agentops-ci-wake/*.json` |

For a thread with an open window (`●` in the menu) the agent's own report replaces
this: `working`, `needs you`, `done` or `parked`, with its reason.

What the store cannot tell: `stalled` covers a closed window, a crashed agent, an
approval prompt and one long command alike, and a working thread whose window is
closed still reads as `working` for up to 10 minutes; whether a window is open
is agent-glow's to say. `+ci` covers only waiters that wake a thread, which today
means Codex (`wakes: codex:<id>`); a Claude session waits on a foreground
`ci-wake` whose state file names no thread. The Claude desktop app's own
archive flag lives outside the transcripts, so archived desktop sessions are
listed.

## Keys (gitops-nixos)

| Key | Runs |
|---|---|
| SUPER+W | `agentops workbench menu` |
| SUPER+SHIFT+W | `agentops workbench new` |
| SUPER+CTRL+W | `agentops workbench wrap` |
| SUPER+A | agent-glow: jump to the agent that needs you |

They are bound in `modules/home/bayleaf/config/hypr/workstation/hyprland.lua`.
Hyprland's PATH includes `~/.local/bin`, where `agentops` and `claude` live.
`--menu "<command>"` swaps rofi for any menu that reads lines on stdin and prints
the chosen one.

## Cross-host presence

`agentops workbench presence` emits the versioned `agentops-workbench-presence/v1`
observation for this host. It contains native tool/session keys, coarse state,
last activity, optional window visibility, CI wait status, store coverage and
the query window/cap. It omits title, folder, branch, free-text reason, prompt,
transcript, credentials and resume commands. Existing `list --json` is the
richer local command. A missing configured store, unreadable store, partial
store read and truncation remain visible. If window visibility cannot be
established, it is null. A missing or unreadable CI-wait source yields null for sessions without a confirmed waiter; malformed records make that source partial.

`agentops workbench fleet --host <ssh-alias>` queries this host plus an explicit
set of existing trusted SSH aliases. Install the same AgentOps version on
those hosts and make `agentops` available to a non-interactive SSH command.
SSH uses existing identity and host-key verification, non-interactive mode and
bounded connection/response time; it does not enroll, infer or change a host
configuration. Only the fixed presence command is invoked. Use `--host` once
per host (up to 16), using a literal `Host` alias in the user SSH configuration, and `--json` for `agentops-workbench-fleet/v1`. The per-host
observed and received times are independent; clock skew, stale snapshots,
partial coverage and unavailable hosts are shown explicitly. A mixed result
is still returned with exit 1 if a host's observation is stale, partial or
unavailable. The local `presence` command exits 0 for a valid observation,
including partial coverage, so peers can classify it accurately.

The host alias plus the native thread key identifies an observation within this
operator SSH scope. Activity and presence are coarse observations and do not
grant access or prove a process has stopped. Continue using the native workbench
on the host holding the session. Managed browser attach and protected context
continuation have distinct runtime/authority contracts.
