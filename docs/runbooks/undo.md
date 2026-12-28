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
Not seen: what goes on after "Move to background and exit", or detached with & or nohup. What goes on after /clear holds others back, but belongs to no turn. Your own edits made during the turn are taken back too.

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

If one folder stops the undo, nothing changes anywhere; `--except shed` leaves it out. If an
undo fails in a later folder, the earlier ones stay taken back. Each further preview and
receipt of that turn names them and the command that brings them back.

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

Nothing is recorded until the hooks are set, for Claude Code and Codex together:

```
agentops undo switch on --dry-run   # shows the entries, changes nothing
agentops undo switch on             # shows them, asks once, keeps a copy, writes
agentops undo switch status
agentops undo switch off            # the way back: takes out exactly these entries
```

`agentops todo` offers the same as the reviewed action `undo-switch`.

It adds entries of its own to `~/.claude/settings.json` and `~/.codex/hooks.json`
(`CLAUDE_CONFIG_DIR` and `CODEX_HOME` are respected; `--tool` picks one), each at the end of
its event's list. Every other byte stays, and `off` gives back the same file. The copies are
in `~/.local/state/agentops/settings-copies`. If one of the files is not plain JSON in the
known form, or changes meanwhile, it says so; an unreadable file leaves both unchanged. It
needs a person at a terminal, except for `--dry-run`, `status` and `check`.

The hooks start from the folder that the `agentops` command leads to, so they follow what is
checked out there. In Codex, trust the 6 new entries once with `/hooks`; `status` can't see that.

Undo also takes back your own edits made during that turn, and it can't recognise changes by
programs that go on in the background after a session ends, so read the preview. If you use
`/clear` while something is running, later undos in that folder may be refused for up to 7
days; `--only FILE` still works.

An entry looks like this. `|| true` matters: a hook that exits with 2 blocks the prompt or
the tool call, and Python does that when the file is missing.

```json
{"hooks": [{"type": "command", "command": "python3 -SE /path/to/agentops/scripts/turn_undo/hook.py 2>/dev/null || true", "timeout": 3}]}
```

| | Events | `PreToolUse` matcher |
| --- | --- | --- |
| Claude Code | `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `Stop`, `StopFailure`, `Interrupt`, `SubagentStart`, `SubagentStop`, `SessionEnd` | `Bash\|Edit\|Write\|MultiEdit\|NotebookEdit\|Monitor\|mcp__.*`; `PostToolUse`: `Edit\|Write\|MultiEdit` |
| Codex | `UserPromptSubmit`, `PreToolUse`, `Stop`, `SubagentStart`, `SubagentStop`, `SessionEnd` | `Bash\|apply_patch\|mcp__.*` |

To remove everything saved, delete `~/.local/state/agentops/undo`.

## How it decides

- The hook before a tool call looks for repositories: around the file an edit names, or
  around the working folder and every path in a shell command, also after `cd`, in quotes,
  through variables the command sets and through `*`. A repository is saved just before the
  first call of the turn that names it, and again when the turn ends.
- Only paths that differ between the two are touched, and only while they are as the turn
  left them.
- A path that changed again stops the undo. Take back later turns first, or leave it out
  with `--except PATH`.
- When another session's turn was open in the same folder, a file that changed meanwhile stops
  the undo, unless the session's own edits explain the change: before each call of Edit, MultiEdit
  or Write the hook notes the file's content and what the call will make of it. If these lead
  without a gap from the content before to the content after, nobody else had a part in it. A
  call counts once `PostToolUse` reports it as done, which a refused or failed one never is.
  Changes by shell commands, by formatters after an edit, by Codex's `apply_patch`, of
  permissions and of the staged state are never explained this way.
- Its save points divide the turn, so what changed before the other session began or after it
  ended is not affected. `--only PATH` takes a file back anyway; `--except PATH` leaves it.
  Worktrees are separate folders.
- A turn whose end is missing, after a crash or a failed save, counts as open until that
  session's next recorded end or its `SessionEnd`.
- A session counts as open after its stop too, while a background command or a subagent of it
  still runs. Each `Stop` lists what runs, and `SessionEnd` closes the session when its
  reason is `other` or `prompt_input_exit`, because background work normally ends with Claude Code.
  "Move to background and exit" sends `prompt_input_exit` too, although the work goes on: see below. After `/clear`, and in other cases where background
  work may go on, the session stays open until its turns expire if something was running. Background
  commands that only read don't count.
- A shell command counts as reading, and so not as work in a folder, only if it is one line made
  of `cat`, `ls`, `head`, `tail`, `wc`, `grep`, `rg`, `stat`, `pwd`, `echo`, `cd`, `true`,
  `sed -n 'N,Mp'` and `git status`, `log`, `diff`, `show`, `rev-parse`, `ls-files` and `blame`,
  joined by `&&`, `;` or `|`. Its words are letters, digits and `. _ / : = @ , + -`, or anything in
  single quotes; `2>/dev/null` is allowed. With a double quote, a comment, a `*` outside quotes,
  another redirection, a second line or anything else it may have written.
- Not seen: a program detached inside a command (`... &`, `nohup`, `setsid`), Codex's background
  commands, and work that goes on after `/exit` with "Move to background and exit". Its session
  counts as closed, so an undo of another session can take back what it writes.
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
- From a folder above the repositories, commands that find their files themselves:
  `find . -delete`, `fd -x rm`, `ls | xargs rm`. They name no repository, so none is saved,
  unless the same turn named it before. `rm */x` and `rm garden/x` are covered.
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
`agentops undo prune` applies them at once.

A hook call takes at most 2 seconds, whatever hangs: work stops after 1.4, and what is left
is killed after 1.75. Looking for paths in a command stops after 0.5. The tool call then goes
ahead. A repository without a save point counts as not saved for that turn, and the next
prompt and the preview say so. After the second save that is too slow, the folder is left out until
the next session. Any other reason for not saving is shown once per session.

Measured: 1.45 s for 40 repositories in which Git hangs and for a session lock that is
never released, 0.5 s for `/nix/store/*/*/*/zzz*`, 0.1 to 0.2 s for 200 KB on one line, and
0.04 to 0.05 s for the next call to the same repositories.
