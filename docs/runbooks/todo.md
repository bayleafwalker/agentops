# The list of steps only you can do: `agentops todo`

`agentops todo` shows what waits for one person: something to do by hand, sign,
decide, sign in to, or look at. The entries are
[operator requests](operator-requests.md) at their existing owner. There is no
second database and no service.

```
2 things wait for you, about 7 min in all

| > 1  Sign the spring newsletter                                    sign, 2 min
|      Waiting: 120 members get the planting calendar.  12 days ago

|   2  Water the herb bed                                         by hand, 5 min
|      Waiting: Planting the basil.  2 days ago
```

The order is by use: a near deadline, how much work an entry frees and how short
it is. Age only decides near-ties.

## Using it

Open an entry with its number or Enter, then:

| Key | What happens |
| --- | --- |
| `d` | Checks that it is still needed, shows exactly what will run and where, runs it when you press Enter, checks the result and records it. For a decision: choose an option or type your own answer. |
| `1` to `6` | On a decision: choose that option. It asks before it records. |
| `h` | You did it by hand. The check runs. Without a check it asks for your word, and records that it was not checked. |
| `s` | Skip until a day (`3d`, `friday`, `2027-01-31`), or `never` with a reason; it asks before it drops the entry. |
| `a` | Ask a question; a paste may have several lines. The answer appears at the same entry. |
| `c` | Copy one command, chosen by number if there are several. It uses `wl-copy`, `xclip`, tmux or the terminal itself (OSC 52) and says which of these it cannot be sure of. |
| `r` | Run one command here: it shows the exact command, asks once, and runs it with `bash` in the entry's directory, in your terminal. Then it shows the exit status. It records nothing; use `h` when the entry is done. |

Rows that start with `|` hold text from agents, repositories or programs. The
other rows are the tool's own. A long entry turns pages with space and `b`.

A command is one unbroken line without a mark, in its own colour, so that you can
select it with the mouse. Your terminal may wrap it. The row above names it, and if it
is long the row below says that it ends there. A path, link or command inside another
text is repeated in this way if the rows cut it. A command with characters other than
plain ASCII, several lines or a long gap can mislead the eye: it is framed with those
characters written as numbers, and is neither copied nor run.

`agentops todo show KEY --commands` prints only the commands, one per line;
`--command 1` prints one.

`d` is there only for a reviewed action. Other commands are marked NOT REVIEWED.
`r` runs them with all your rights, just as if you had pasted them, so read them
first. It refuses if the entry names another machine or changed in the meantime.

A failed attempt with `d` stays on the list with what went wrong. It is
never recorded as done.

When the list opens, and with `r`, it fetches the reviewed actions again and runs
the checks that say `auto_check = true`. An entry whose check already passes leaves
the list. What the action does and the evidence are shown and recorded. After a
failed or unfinished attempt a passing check is not enough; you confirm it with `d`
or `h`. An attempt without a result is shown as started, and `d` asks before it runs
a second time.

An entry or action that cannot be read is named as such. The others still work.

Without a terminal, with `--plain` or with `--json`, the list is only printed: no
check runs and nothing changes. If the server cannot be reached, the last copy is
shown with its age and can only be read (exit code 3). Without a copy it says that
what waits is unknown, which is not the same as an empty list.

## Settings, once

`~/.config/agentops/todo.json`:

```json
{
  "schema": "agentops-todo-config/v1",
  "remotes": ["https://github.com/example/"],
  "workspace": "~/src",
  "profile": "~/.config/example/profile.json",
  "default_item": 12
}
```

- `remotes`: servers and accounts whose repositories may define actions. Every
  checkout in `workspace` whose origin is there counts, if the folder has the same
  name as the repository; nothing is set up per repository. Without the file it is the account that this program came from.
- `profile`: the Vuoro client profile, if `AGENTOPS_VUORO_PROFILE` is not set.
- `default_item`: the tracker item for entries that name none. The owner links every
  request to a work item.

## For agents

```sh
agentops todo add entry.json            # add, or update by key; - reads stdin
agentops todo add entry.json --dry-run  # check it, record nothing
agentops todo withdraw KEY --reason "It rained"
agentops todo questions                 # open questions from the user, any session
agentops todo answer KEY "The left tap"
agentops todo show KEY --json           # how it ended: the note, the decision, the reason
```

Add only what needs the person. An entry looks like this:

```json
{
  "key": "water-the-herbs",
  "title": "Water the herb bed",
  "why": "The pump may only run while someone is at home.",
  "kind": "hands",
  "minutes": 5,
  "waiting": "Planting the basil.",
  "items": [12],
  "where": {"host": "garden-pi", "directory": "-"},
  "action": {"repo": "garden", "id": "water-plants", "params": {"bed": "herbs", "minutes": 3}},
  "precondition": {"check": "Read the soil sensor", "result": "dry", "checked_at": "2026-05-01T09:00:00Z"},
  "expected": "The sensor says wet.",
  "way_back": "None needed; the valve closes by itself."
}
```

`kind` is `hands`, `sign`, `decide`, `sign-in` or `look`. Instead of `action`, give
`steps`: `[{"say": "Open the tap.", "run": "tap --open"}]`, where `run` is optional.
A decision has `options`, each with `label` and `outcome`, one of them
`recommended`. Optional: `by` (a real deadline), `check` (a command shown as text)
and `fresh_days`.

An entry is refused without a reason, a precondition checked in the last seven
days, an expected result and a way back. It is also refused if its check already
passes. The same `key` always means the same entry. What the user closed comes
back only with `--again "new reason"`, which the user sees.

## Reviewed actions

A repository lists its actions in `.agentops/todo-actions.toml`. Private actions
belong in private repositories.

```toml
schema = "agentops-todo-actions/v1"

[actions.water-plants]
effect = "Opens the valve of one plant bed for a few minutes."
way_back = "None needed; the valve closes by itself."
run = ["python3", "@/scripts/bed.py", "water", "{bed}", "--minutes={minutes}"]
check = ["python3", "@/scripts/bed.py", "is-wet", "{bed}"]
auto_check = true

[actions.water-plants.params.bed]
type = "choice"
values = ["herbs", "roses"]

[actions.water-plants.params.minutes]
type = "integer"
min = 1
max = 10
```

- `check` is required and must only read. It ends with 0 when the step is done and
  10 when it is not. Anything else, such as a crash, means "cannot tell". Its last
  line is the evidence.
- Each command is a script of the same commit: `@/path`, or `python3`, `bash`, `sh` or
  `node` followed directly by `@/path`. Inline code, options before the script and
  other programs are refused; put them in the script.
- If looking is the whole step, let `run` keep a short note of what it found and let
  `check` read that note: the step is done when the look was made, whatever it found.
- `run` may be missing: then the user does it by hand and the check is automatic.
- `ready` is an optional second check: 0 means that it can be done now.
- A parameter is one argument, or part of one. It
  is never a shell line, a file name after `@/`, or a value that starts with `-`.
- Parameters are `choice` (`values`), `integer` (`min`, `max`) or `text`
  (`pattern`, `max_length`).
- Each command starts in its own new copy of the commit, which is deleted afterwards,
  so it cannot leave files there for the next one. It gets only a
  few variables such as `PATH`, `HOME` and `SSH_AUTH_SOCK`. A script sets the rest.
- `auto_check = true` lets the check run when the list opens. Use it only for a quick
  check that needs no person and has no side effects.
- `needs_terminal`, `needs_key`, `check_seconds` and `settle_seconds` (how long an
  effect may take to show).

`agentops todo check-actions .agentops/todo-actions.toml` checks a file.

## What is protected, and what is not

- A request can only name an action and its parameters. The definition and its
  scripts are fetched from `main` on the allowed server into memory. Every check and
  run gets a new copy in a directory that only you can enter. If `main` moves
  between showing and running, or the entry changes, nothing runs.
- If your Git settings send the approved address to another one (`insteadOf`), the
  action is refused.
- "Reviewed" means "on `main` of an allowed repository". It is as good as the rules
  for getting there. Interpreters, and programs that a script calls, come from your
  `PATH`.
- Text from requests is shown without escape sequences, control characters or
  invisible characters, and every row of it starts with `|`, except the unbroken lines
  to copy. It can still say
  something untrue, or use letters that look like others in a title or a reason.
- Acting needs a real terminal, and a session that is marked as an agent's is
  refused. This stops accidents and non-interactive callers. It does not stop a
  program that runs as the same user and wants to pretend: it can open a
  pseudo-terminal, clear the markers, change the settings file, change the
  new copy in the moment before it runs, or run the script itself. What an account
  must never do has to be prevented by the rights of its
  credentials or a hardware key, not by this list.
- Everything with the same profile writes under one identity, so the record cannot
  prove that a person pressed the key.

## How it is stored

An entry is an `operator-request/v1` packet with procedure version
`agentops-todo/1`. Its request ID is derived from the key. Attempts, questions and
"not doing it" are progress events on the steps `do`, `ask` and `skip`. Done is
`report-performed`, followed by an attestation if the profile has that right.
"Never" is `decline`, or without that right the reason on `skip` and withdrawn links.
A later entry with the same key is a new request.
