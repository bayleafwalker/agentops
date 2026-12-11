# Workbench: reopen agent threads

`agentops workbench` treats the thread, not the terminal window, as the unit of
work. It reads the session stores Codex, Claude Code and OpenCode already keep,
lists the threads newest activity first, and reopens one in kitty in its
folder, already resumed. It owns no agent behaviour and keeps no state of its
own: it only reads the stores and starts kitty. Window state (which window is
working or waiting) belongs to agent-glow in gitops-nixos, not here.

```bash
agentops workbench list                 # last 7 days, newest first
agentops workbench list --days 30 --json
agentops workbench open codex:<id>      # kitty --directory <folder> codex resume <id>
agentops workbench pick                 # rofi menu of the list, opens the choice
```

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
started: `cli`, `app` (the Codex app), `desktop` (the Claude desktop app),
`-side` when a Claude session was started from another session, `tui`
(OpenCode). Hidden unless `--hidden`: Codex subagent and guardian threads and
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

What it cannot tell yet: `stalled` covers a closed window, a crashed agent, an
approval prompt and one long command alike, and a working thread whose window is
closed still reads as `working` for up to 10 minutes; whether a window is open
is agent-glow's to say. `+ci` covers only waiters that wake a thread, which today
means Codex (`wakes: codex:<id>`); a Claude session waits on a foreground
`ci-wake` whose state file names no thread. The Claude desktop app's own
archive flag lives outside the transcripts, so archived desktop sessions are
listed.

## Binding it in Hyprland

SUPER+A is agent-glow's jump to the longest-waiting window. SUPER+W is free in
`modules/home/bayleaf/config/hypr/workstation/hyprland.lua` (gitops-nixos):

```lua
hl.bind(mainMod .. " + W", hl.dsp.exec_cmd("agentops workbench pick"), { description = "Reopen an agent thread" })
```

Hyprland's PATH includes `~/.local/bin`, where `agentops` and `claude` live. To
widen the menu, bind `agentops workbench pick --days 30`; `--menu "<command>"`
swaps rofi for any menu that reads lines on stdin and prints the chosen one.
