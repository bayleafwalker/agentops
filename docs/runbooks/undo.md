# Take back one agent turn: `agentops undo`

Puts files back as they were before one turn of a coding agent, including what its shell
commands and subagents changed, in every repository the turn worked in. The undo can be
undone.

```
$ agentops undo turn
Turn 12, session 4f1c9a20, 3 min ago, in /home/ana/garden

Change back (1):
  plan.py
Bring back (2):
  lib/seed.py
  notes.txt
Remove (1):
  lib/moved.py
Can't be taken back (1):
  server.pem  - stays: looks like a secret, so it could not be brought back again

Covered are repositories that the agent's own commands and edits named, from that moment on; what a script changes elsewhere is not seen.
Never taken back: commits, branches, pushes, messages, databases, running programs, files outside Git working folders and files Git ignores.

Put the files back? This can be undone. [y/N] y
● took back turn 12: 4 file(s) put back, 1 could not be
next: agentops undo turn 14   # brings the changes back
```

In a repository, the list and the numbers are about that folder. Anywhere else, or with
`list --everywhere`, they are about sessions and all their folders:

```
$ agentops undo list
          ID  WHEN         SESSION   FILES  WHAT
  4f1c9a20:3  3 min ago    4f1c9a20      6  turn in garden, shed
$ agentops undo turn 4f1c9a20:3
```

If one folder stops the undo, nothing changes anywhere; `--except shed` leaves it out.
 
Without a terminal, `undo turn` prints the
preview and the command with a code that applies exactly that preview.

## What the tools do by themselves

Checked against the official documentation on 2026-12-27.

| | Claude Code `/rewind` | Codex CLI 0.180 | `agentops undo` |
| --- | --- | --- | --- |
| Edits by the agent's file tools | yes | no | yes |
| Files that only shell commands changed | no | no | yes |
| Edits by most subagents | no | no | yes, if they end before the turn does |
| Links | no | no | yes; hard links with a warning |
| Your later edit to the same file | can be lost | - | stops the undo |
| Staged state | not described | no | yes |
| The conversation | yes | fork only | no |

Sources: [checkpointing](https://code.claude.com/docs/en/checkpointing) and
[Codex commands](https://learn.chatgpt.com/docs/developer-commands). `codex features list`
names its earlier `undo` as removed. Use `/rewind` when you want the conversation back
too, or when only the agent's file tools were involved.

## Switching it on

Nothing is recorded until the hooks are set. Keep `|| true`: a hook that exits with 2
blocks the prompt or the tool call, and Python does that when the file is missing.

Claude Code, merged into `hooks` in `~/.claude/settings.json`:

```json
{
  "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "python3 -SE /path/to/agentops/scripts/turn_undo/touch.py 2>/dev/null || true", "timeout": 15}]}],
  "PreToolUse": [{"matcher": "Bash|Edit|Write|MultiEdit|NotebookEdit|Monitor|mcp__.*", "hooks": [{"type": "command", "command": "python3 -SE /path/to/agentops/scripts/turn_undo/touch.py 2>/dev/null || true", "timeout": 15}]}],
  "Stop": [{"hooks": [{"type": "command", "command": "python3 -SE /path/to/agentops/scripts/turn_undo/touch.py 2>/dev/null || true", "timeout": 15}]}],
  "StopFailure": [{"hooks": [{"type": "command", "command": "python3 -SE /path/to/agentops/scripts/turn_undo/touch.py 2>/dev/null || true", "timeout": 15}]}],
  "Interrupt": [{"hooks": [{"type": "command", "command": "python3 -SE /path/to/agentops/scripts/turn_undo/touch.py 2>/dev/null || true", "timeout": 15}]}],
  "SessionEnd": [{"hooks": [{"type": "command", "command": "python3 -SE /path/to/agentops/scripts/turn_undo/touch.py 2>/dev/null || true", "timeout": 15}]}]
}
```

Codex, merged into `hooks` in `~/.codex/hooks.json`: the same `UserPromptSubmit`, `Stop`
and `SessionEnd` entries, and `PreToolUse` with the matcher `Bash|apply_patch|mcp__.*`.
Then trust them with `/hooks`.

To switch it off, remove the entries. To remove everything saved, delete
`~/.local/state/agentops/undo`.

## How it decides

- The hook before a tool call looks for repositories: around the file an edit names, or
  around the working folder and every path in a shell command, also after `cd`, in quotes,
  through variables the command sets and through `*`. A repository is saved just before the
  first call of the turn that names it, and again when the turn ends.
- Only paths that differ between the two are touched, and only while they are as the turn
  left them.
- A path that changed again stops the undo. Take back later turns first, or leave it out
  with `--except PATH`.
- When another session worked in the same folder during the turn, their changes can't be
  told apart. Name the files with `--only PATH`. Worktrees are separate folders. A session
  that crashed in the middle of a turn counts as still working until its next stop.
- What an agent does after its turn has ended, for example in a background task, is a turn
  of its own from the next tool call on.
- After an undo that was killed, the next one cleans up. If files are still half exchanged,
  it names the command that repairs them.
- Your own edits made while the turn ran can't be told apart either. Read the preview.
- A turn whose end was not reported counts everything until the next message, or until now. The preview says so.
- On another branch than before the turn it refuses. Commits made since stay.

## What is not covered

- Files Git ignores. They are never copied, overwritten or removed. One that vanished in the
  turn is named, when Git listed it by itself and not only through its ignored folder.
- Files that were ignored when they were last seen, until they are committed.
- Files that look like secrets, by name (`.env`, `*.pem`, `id_ed25519`, ...) or content
  (private keys, common token forms). This is a filter for common forms, not a guarantee: an unusual
  secret in a file that Git does not ignore is copied into the store.
- Files that go through a Git filter other than LFS, for example an encrypting one.
- Files over 10 MB, folders with over 1,000 new files, nested repositories and submodules.
- Repositories that no command names: one that a script or program changes by itself, or
  one under a path that is only known when the command runs. In Codex also one that is
  given only as the working folder of a single command, because hooks do not see that.
- Changes made before the first command that names the repository.
- Files in no Git working folder. The first edit of one is reported once per session.
- Files marked `assume-unchanged` or `skip-worktree`, owners, extended attributes, and
  permissions other than "executable" on files that were unchanged before the turn.
- A program that holds a file open keeps writing to the version that was moved away.

## Safety and cost

The store is outside the repository, holds plain files and has no refs, so a push can't
carry it. New versions are written before anything is touched. Each present file is
moved aside, compared with the save point and only then replaced; any failure puts all
files back. Git's own index lock is held meanwhile.

Measured on a busy workstation (medians of 7 to 15): 21 ms before a prompt or a tool call that
names nothing new, of which 7 ms are Python itself; 71 ms before the first call that names
a repository of 2,000 files; about 100 ms for ten at once, and the same at the end of the
turn. One save takes about 140 ms with 5,000 files and 300 ms with 50,000.

Turns are kept for 7 days, at most 200 per folder; undos for 30 days, at most 100 per
folder. When all folders together exceed 1 GB, the oldest turns go first. The limits are
applied by the first hook or undo after six hours, for every folder, in the background;
`agentops undo prune` applies them at once. A turn that
cannot be saved continues; the reason is shown once per session. If a save takes over 5
seconds, it stops and stays off for that folder until the next session.
