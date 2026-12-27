# The list of steps only you can do: `agentops todo`

`agentops todo` shows what waits for one person: something to do by hand, sign,
decide, sign in to, or look at. The entries are
[operator requests](operator-requests.md) at their existing owner. There is no
second database and no service.

```
2 things wait for you, about 7 min in all

> 1  Sign the spring newsletter                                      sign, 2 min
     Waiting: 120 members get the planting calendar.  12 days ago

  2  Water the herb bed                                           by hand, 5 min
     Waiting: Planting the basil.  2 days ago
```

The order is by use: a near deadline, how much work an entry frees and how short
it is. Age only decides near-ties.

## Using it

Open an entry with its number or Enter, then:

| Key | What happens |
| --- | --- |
| `d` | Checks that it is still needed, shows exactly what will run and where, runs it when you press Enter, checks the result and records it. For a decision: choose an option or type your own answer. |
| `h` | You did it by hand. The check runs. Without a check it asks for your word, and records that it was not checked. |
| `s` | Skip until a day (`3d`, `friday`, `2027-01-31`), or `never` with a reason. |
| `a` | Ask a question. The answer appears at the same entry. |

`d` is there only for a reviewed action. Other commands are text to copy, marked
NOT REVIEWED. A failed attempt stays on the list with what went wrong. It is
never recorded as done.

When the list opens, it runs the checks of reviewed actions. An entry whose check
already passes leaves the list, and the evidence is shown and recorded. After a
failed attempt a passing check is not enough; you confirm it with `d` or `h`.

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
  checkout in `workspace` whose origin is there counts; nothing is set up per
  repository. Without the file it is the account that this program came from.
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

[actions.water-plants.params.bed]
type = "choice"
values = ["herbs", "roses"]

[actions.water-plants.params.minutes]
type = "integer"
min = 1
max = 10
```

- `check` is required and must only read. It ends with 0 when the step is done and
  1 when it is not; anything else means "cannot tell". Its last line is the evidence.
- `run` may be missing: then the user does it by hand and the check is automatic.
- `ready` is an optional second check: 0 means that it can be done now.
- `@/` is a file in the same commit. A parameter is one argument, or part of one. It
  is never a shell line, a file name after `@/`, or a value that starts with `-`.
- Parameters are `choice` (`values`), `integer` (`min`, `max`) or `text`
  (`pattern`, `max_length`).
- `directory`: `reviewed` (the unpacked commit, the default), `checkout` or `home`.
- `needs_terminal`, `needs_key`, `auto_check` (false if the check should not run when
  the list opens), `check_seconds` and `settle_seconds` (how long an effect may take
  to show).

`agentops todo check-actions .agentops/todo-actions.toml` checks a file.

## What is protected, and what is not

- A request can only name an action and its parameters. The definition and its
  scripts are fetched from `main` on the allowed server, unpacked apart from every
  checkout, and run from there. If `main` moves between showing and running, or the
  entry changes, nothing runs.
- "Reviewed" means "on `main` of an allowed repository". It is as good as the rules
  for getting there. Programs named without `@/`, such as `python3` or `git`, come
  from your `PATH`, and an action with `directory = "checkout"` works on your files.
- Text from requests is shown without escape sequences, control characters or
  invisible characters, behind a `|`. It can still say something untrue.
- Acting needs a real terminal, and a session that is marked as an agent's is
  refused. This stops accidents and non-interactive callers. It does not stop a
  program that runs as the same user and wants to pretend: it can open a
  pseudo-terminal, clear the markers, change the settings file, or run the script
  itself. What an account must never do has to be prevented by the rights of its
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
