# The list of steps only you can do: `agentops todo`

`agentops todo` shows what waits for one person: something to do by hand, sign,
decide, sign in to, or look at. The entries are
[operator requests](operator-requests.md) at their existing owner. There is no
second database and no service.

```
2 things wait for you, about 7 min in all

| > 1  Sign the spring newsletter                                    sign, 2 min
|      Waiting: 120 members get the planting calendar.
|      Name: sign-newsletter, 12 days ago

|   2  Water the herb bed                                         by hand, 5 min
|      Waiting: Planting the basil.
```

The order is by use: a near deadline, how much work an entry frees and how short
it is. Age only decides near-ties.

## Using it

The chosen entry is told in full, with its name. The name never changes. A number stays
with its entry until you read the list again with `r` or open it again, so gaps show what
is done. In a message, use the name or the title.

On the list, `/` finds an entry by its name or by words from its title. `f` shows only
those that take 10 minutes or less.

Open an entry with its number or Enter, then:

| Key | What happens |
| --- | --- |
| Enter | Goes through the steps one by one, or goes on where you were. See below. |
| `d` | Checks that it is still needed, shows exactly what will run and where, runs it when you press Enter, checks the result and records it. For a decision: choose an option or type your own answer. |
| `1` to `6` | On a decision: choose that option. It asks before it records. |
| `h` | You did it by hand. The check runs. Without a check it asks for your word, and records that it was not checked. |
| `s` | Skip until a day (`3d`, `friday`, `2027-01-31`), or `never` with a reason; it asks before it drops the entry. |
| `m` | Not mine: leave this entry to its author. See below. |
| `a` | Ask a question; a paste may have several lines. The answer appears at the same entry. |
| `c` | Copy one command, chosen by number if there are several. It uses `wl-copy`, `xclip`, tmux or the terminal itself (OSC 52) and says which of these it cannot be sure of. |

`m` has two answers. Both take the entry off the list and take a remark if you want.

- `1`, you decide: its author makes this choice. The page shows what the author recommends
  and the way back, or that there is none.
- `2`, you could already decide this: the same, and `results` tells the author, with a count,
  that it did not have to ask.

This hands over the choice. It isn't approval to delete, publish, sign, spend or change access;
whatever needed your approval before still does. If only you can do the step, `1` is missing and `2`
says "find a way without me, or explain why it needs me". That holds for `sign` and `sign-in`,
for an action that needs a key or cannot be read, and for steps that name a key, a password or a
signature. It approves nothing.

Until its author takes it, `u` on the list shows it and takes it back.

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

`d` is there only for a reviewed action. Other commands are marked NOT REVIEWED:
they run with all your rights, just as if you had pasted them, so read them first.

A failed attempt with `d` stays on the list with what went wrong. It is
never recorded as done.

When the list opens, and with `r`, it fetches the reviewed actions again and runs
the checks that say `auto_check = true`. An entry whose check already passes leaves
the list, unless it is one that no program may take off ([the rule](#what-it-notices-by-itself)).
What the action does and the evidence are shown and recorded. After a failed or
unfinished attempt a passing check is not enough; you confirm it with `d` or `h`. An attempt without a result is shown as started, and `d` asks before it runs
a second time.

An entry or action that cannot be read is named as such. The others still work.

Without a terminal, with `--plain` or with `--json`, the list is only printed: no
check runs and nothing changes. If the server cannot be reached, the last copy is
shown with its age and can only be read (exit code 3). Without a copy it says that
what waits is unknown, which is not the same as an empty list.

### Something to sit down for

Some entries have no steps, such as "Decide together what the garden is for". The page says
why it needs you, what to have ready and what a good end looks like.

| Key | What happens |
| --- | --- |
| Enter | Starts it. If its author named a command that opens the right place, you see it and Enter runs it. |
| `d` | Done. With `r` you can add a short note for its author. |
| `w` | Partly done: you type what is left. It stays on the list and shows that. |
| `s` | Not now: until a day, or never. |

`m`, `a`, `c` and `q` work as everywhere. No program takes such an entry off the list.

### Step by step

Each step is one screen: what to do, the whole command, what you should see, and when
to stop. A line of marks shows how far you are.

| Key | What happens |
| --- | --- |
| Enter | Runs the command that is shown, in the entry's directory and in your terminal. When it looks right, Enter goes on. For a step without a command it means done. |
| `e`, `w`, `s` | Only at a step without a command: done, with a note for its author; partly done, with what is left; not now. Your notes go into whatever is recorded next, however you leave the entry, and are shown before that. |
| `c` | Copies the command and stays. Enter then means that it worked. |
| `x` | At a command: something is wrong. The step, its command and the output are filled in, and you can add a sentence. You see exactly what is sent before it is sent. |
| `n`, `p`, `a`, `q` | Skip, the step before, ask about this step, leave. |

- A step stops at an exit status other than 0, or if the text that its author expects
  is missing. Then you report it, try again, or go on anyway with `g`. A step that you passed
  over is marked `!`, not done, and the record names it.
- If a step prints a value that a later one needs, it is kept and put into that command
  as text before you see it. A value that is missing is asked for. Only letters, digits and
  `. _ : / @ % + = , -` go in, and no `-` at the start, so a value cannot run as code
  wherever it lands. Any other value is shown, and you fill it in yourself with `c`.
- If the terminal closes while a command runs, the step says that it may still be running
  and asks before it runs a second time.
- Every command starts anew in the entry's directory. A `cd` or `export` does not reach
  the next step.
- Where you are, and the values, are kept on this machine only. The list shows
  `step 4 of 8`. A value that looks like a secret is not kept.
- After the last step it names the steps that were skipped or failed; their number goes back
  to them. Then it offers the entry's check, shows what you should see, and asks
  before it records the entry as done. The record names those steps.
- A command that names another machine or a missing directory can only be copied.
- A command runs only if all of it is on the screen, and not if the window changed its size
  after it was shown.
- In a report, what looks like a secret is replaced by `[masked]`. After a word
  such as password, secret, token or authorization that is the rest of the line. It catches the
  usual forms, not every one, so read the text before you send it.

## What it notices by itself

`agentops todo sweep` looks once at every entry and starts nothing that changes
something else. `--dry-run` only tells.

- Settled, by `done_when`: the entry leaves the list with the evidence. `u` on the list, or
  `agentops todo --settled`, shows what left without you in the last 7 days. There you can
  bring it back, and then no program takes it off again.
- Never taken off by a program: things to decide, sign or look at; an entry you have
  started, tried, asked about or begun the steps of; one you brought back; one whose author
  left a field blank; and one that says `cannot_check`, even if the check of its reviewed
  action passes. If its conditions hold, it is marked. With `cannot_check` there is nothing
  to look at, so only its age or closed work items mark it.
- The same rule holds when you open the list or press `r`. Then only the checks of reviewed
  actions run; the other conditions are left to the sweep and to opening an entry.
- Marked "probably not needed" or "may be out of date": its pull request was closed without
  a merge, its work items are closed, or its author has not confirmed it for `fresh_days`
  (14 if not given). Adding the entry again confirms it.
- A source that fails or does not answer counts as unknown. It settles nothing.

When you open an entry it looks again. If the entry is settled, it says so before you
start. It also names folders, programs and variables that the steps need and that are not
here. That is a hint: it reads simple commands only.

To do this every hour, once, from the main checkout:

```sh
agentops todo timer install   # a systemd user timer; way back: agentops todo timer remove
agentops todo timer status
```

## The record

What came of each entry is kept for good in your audit ledger, as events of the type
`todo.outcome`: done, decided, partly done, failed, put off, dropped, left to its author,
withdrawn, or settled by a program. Each names the entry, who settled it, what was run or
decided, whether it was checked and with what result, when, and which session raised it.

```sh
agentops todo log                    # the last 30 days, newest first; --since, --mine, --json
agentops todo log water-the-herbs    # one entry
```

- What a command printed, what you typed and values that were filled in are never in it. A
  decision in your own words is recorded as such, without the words.
  `agentops todo show NAME` has them, from the server.
- It is written in the background after your key. If auditctl or the server is away, nothing
  is lost and you see nothing of it: the next action, `agentops todo log` or the hourly sweep
  adds what is missing, each thing once.
- The ledger is the one in `workspace` (see the settings). It must lie outside every Git
  repository, because entries may be about private projects; another one is refused.
- It is auditctl and not kctl: these are events, and kctl held reviewed knowledge and is retired.

## Settings, once

`~/.config/agentops/todo.json`:

```json
{
  "schema": "agentops-todo-config/v1",
  "remotes": ["https://github.com/example/"],
  "workspace": "~/src",
  "profile": "~/.config/example/profile.json",
  "default_item": 12,
  "ledger": "~/src"
}
```

- `remotes`: servers and accounts whose repositories may define actions. Every
  checkout in `workspace` whose origin is there counts, if the folder has the same
  name as the repository; nothing is set up per repository. Without the file it is the account that this program came from.
- `profile`: the Vuoro client profile, if `AGENTOPS_VUORO_PROFILE` is not set.
- `default_item`: the tracker item for entries that name none. The owner links every
  request to a work item.
- `ledger`: the folder with `.auditctl` and `.auditctl-id` for [the record](#the-record).
  Without it, `workspace`.

## For agents

```sh
agentops todo add --example > entry.json   # to fill in; also: --example session, decide, action
agentops todo add entry.json            # add, or update by key; - reads stdin
agentops todo add entry.json --dry-run  # check it, record nothing
agentops todo withdraw KEY --reason "It rained"
agentops todo take KEY "I use mint"      # take what the user left to you
agentops todo questions                 # open questions from the user, any session; free ones first
agentops todo pick KEY                  # take one before you answer; again within 10 minutes: still at it
agentops todo answer KEY "The left tap"
agentops todo show KEY --json           # how it ended: the note, the decision, the reason
```

To see what the user sees, and what became of your entries:

```sh
agentops todo view                      # the user's list; --width 60 for a narrow window
agentops todo view KEY                  # the page of one entry, its keys, and why a key is missing
agentops todo results --since 3d --mine # what came back and what to do next; also --json
agentops todo log KEY                   # the lasting record of what was run or decided
agentops todo practice entry.json       # press the keys yourself on a throwaway list
```

- `view` and `results` only read. They start no command and no check, so `view` says what the
  real page would look up in addition.
- `practice` needs a terminal for the keys; without one it prints the pages. It is marked
  PRACTICE on every page. Nothing reaches the server or the clipboard and no command or check
  of the entry runs: it shows what would run, and you say whether it worked. For a reviewed
  action it reads the definition from `main`, as the real page does.
- `results` says who recorded each thing: the user at the terminal, a program, or an agent.
  A question, a wait and a doubt are told for as long as they stand, whatever `--since` says.
- `partly done` stays on the list. Do what you can of what is left; do not add it again.
- `left to you` (`"kind": "delegated"`) hands you the choice, not the permission: whatever
  needed the user's approval before still does. It stays open until you end it with
  `agentops todo take KEY "what you do"`; until then the user can take it back. If it needs the
  user, add it again with `--again` and why.
- `could_have_decided` means that the choice was yours without asking. It never means that an
  approval, a signature or a sign-in can be left out next time. `find_another_way` means: look for
  a way without the user, or explain why it needs the user.
- Each entry shows which session added it and last changed it. That is what the session says
  about itself.

In the user's own list an agent cannot run, decide, skip or close anything. It can take an
entry off in two other ways: `withdraw`, recorded as withdrawn by its author, and `sweep`, but
only if the entry's `done_when` holds, and recorded as settled by a program with the evidence.
The user is refused too in a terminal that an agent started, such as one inside the OpenCode
app or in a `tmux` server first started from a Claude Code session: open a normal terminal.

When you write to the user about an entry, use its title or its name (`key`), never its
number: numbers change. `--plain` therefore shows names.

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
  "way_back": "None needed; the valve closes by itself.",
  "done_when": {"action_check": true},
  "no_routine": "The timers on garden-pi only read sensors; none waters this bed."
}
```

`where` names the machine and the directory. Write `-` for both if the step is on a
website or on no particular machine; never guess a host.

`kind` is `hands`, `sign`, `decide`, `sign-in`, `look` or `session`. Instead of `action`, give
`steps`, where only `say` is required:

```json
[
  {"say": "Prepare the watering plan.", "run": "tap plan", "expect": "One bed, and a plan number.",
   "expect_match": "plan [0-9]+", "if_wrong": "It names more than one bed.",
   "gives": {"name": "PLAN", "pattern": "plan ([0-9]+)"}},
  {"say": "Open the tap.", "run": "tap open --plan \"$PLAN\"", "expect": "Water at the herbs."}
]
```

- `expect` and `if_wrong` are for the person: what it looks like when it worked, and when
  to stop and what to send. `expect_match` is text or a pattern that must be in the output.
- `gives` names a value in the output, by a pattern whose first group is the value. A
  later step uses it only as `$PLAN` or `${PLAN}`, also inside quotes or `ssh`; forms such as
  `${PLAN%/}` are refused, because they would run empty, and so is `$PLAN>file`, where bash takes a number for a file
  descriptor: write a space before `<` or `>`. Let the value be plain: see above. A
  variable that no earlier step gives and the command does not set is refused. Write `<bed>` for what only the user can fill in.
- More than four commands are hard to follow. Make them one script or a reviewed action.

Something to sit down for is a `session`. It may be vague, and needs no more than this:

```json
{
  "key": "plan-the-garden",
  "title": "Decide together what the garden is for",
  "kind": "session",
  "minutes": 45,
  "why": "It is about what you like, which nobody else can say.",
  "waiting": "The plan for the spring.",
  "ready": "The drawing of the beds.",
  "expected": "Two or three sentences that a plan can start from.",
  "open": "claude --resume 0a1b2c3d",
  "where": {"host": "workstation", "directory": "~/garden"}
}
```

- `expected` is what a good end looks like. `ready` may be `Nothing`.
- `open` is the one command that opens the right agent session or place, in `where`. Leave it
  and `where` out if there is none. It works as it is, with nothing to fill in.
- `precondition`, `way_back` and `done_when` may be given. It has no steps, action or options.

A decision has `options`, each with `label` and `outcome`, one of them
`recommended`. Optional: `by` (a real deadline), `check` (a command shown as text)
and `fresh_days`.

`done_when` says how a program can see that the entry is settled. It is one of these
forms, or a list of up to four that must all hold. It is never a command.

| Form | Settled when |
| --- | --- |
| `{"item_closed": 12}` | the work item is done (see below) |
| `{"pull_request": "github:garden/tools#5"}` | it is merged (see below); with `"is": "closed"`, closed is enough. Also `forgejo:owner/name#5`. |
| `{"release": "github:garden/tools", "at_least": "1.2.0"}` | that release or a later one is published; `"tag_prefix"` if its tags have one other than `v` |
| `{"installed": "gardenctl", "at_least": "1.2.0", "host": "workstation"}` | the uv tool has that version |
| `{"file": "~/status.json", "host": "workstation"}` | the file exists; with `"json": "/disks/0/ok"` and `"equals": true`, it holds that value |
| `{"action_check": true}` | the check of its own reviewed action passes; the action needs `auto_check = true` |
| `{"cannot_check": "Only the user can see the colour."}` | never by itself |

A merged pull request or a closed work item is about other work, so alone it only marks the
entry. Add `"proves": "The merge starts the job that opens the valve."` to say why it shows
that this step was done; then the entry can leave the list.

`no_routine` says where you looked for a timer, backup or other routine that already does
this. A decision does not need it. Entries from before these two fields keep working; add
them again with `done_when` so that the list can notice when they are settled.

An entry is refused without a reason, a precondition checked in the last seven
days, an expected result and a way back. It is also refused if its check already
passes. The same `key` always means the same entry. What the user closed comes
back only with `--again "new reason"`, which the user sees.

These faults are refused too, each with what to do instead: a placeholder such as `CARD` or
`N` in a command; a command that a step only describes; a file to write by hand;
and a step that asks the user to pass work to an agent. Other doubts are a note: no command at
all, which is fine for steps by hand, or 45 minutes and more, which is fine if a command or the
hands need that long. Entries that are on the list already are not judged.

## Who answers a question

A question belongs to its entry, not to a session. The list says who has it: `received`,
`with claude since 13:06`, `waits until 23:00, allowance`, `answered`, `no answer found: ...`, or
`nobody is listening` if no sign came for three minutes.

`agentops todo listen` looks every half minute, with one request and no model.

1. The session that raised the entry goes first if it wrote something in the last five minutes. It is
   told which entry, without your text, and has two minutes to `pick` it. Codex gets a queued message.
   Claude Code needs `hooks/todo-question.sh` as a `PostToolUse` hook for all tools; without it, it is
   not waited for.
2. Otherwise a small fresh session answers: Claude Code, else Codex, else OpenCode if it is set up. It
   gets the entry, your question and a copy of the committed files of the entry's repository.
3. If all are used up, the question waits until the first is back. A model on this machine may explain
   meanwhile, but gives no steps.

One question at a time, at most 20 starts a day, five minutes for an attempt. After two failed attempts
it says that there is no answer; asking again starts afresh.

```sh
agentops todo listen install    # every day; way back, and the switch to turn it off: listen remove
agentops todo listen status
agentops todo listen            # one look, now
```

`todo-answering.json` beside the settings file may change `per_day`, `minutes`, `claude_model`,
`codex_model`, `local_url` with `local_model`, and `opencode_model` with `opencode_repos`. OpenCode
sends entries to an external provider: name only repositories whose entries may go there. What each
answer took is in `~/.local/state/agentops/todo/answering.jsonl`.

What holds an answerer is how it is started. Claude Code and OpenCode run in a service that sees only
their program, that copy and their own login, with tools that only read; Codex runs in its own sandbox
without a network. No API key is passed on. None of them reaches the list: they return fields, and the
listener can only store an answer or corrected steps. A command passes the checks of a new entry, is
shown whole and as not reviewed, and `Careful:` names what this program finds doubtful, for example that
it deletes something or comes only from text you pasted. A model can still be wrong or be misled by
pasted text: read the command before you run it.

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
- Acting needs a real terminal. It is refused if a variable marks the session as an
  agent's, or if a process of Claude Code, Codex or OpenCode is above it; that also holds
  after `env -i` or `sudo`, and in a pseudo-terminal. Each closure, question and failed try
  keeps the names of the processes above it, and `results` points out an agent among them.
- This stops accidents. It misses a process that the service manager or an already running
  `tmux` server starts, an agent program with another name, and systems without `/proc`; the
  recorded names then show no agent, only an unusual chain. It does not stop a
  program that runs as the same user and wants to pretend: it can write to the
  server without this list, change the settings file, change the
  new copy in the moment before it runs, or run the script itself. What an account
  must never do has to be prevented by the rights of its
  credentials or a hardware key, not by this list.
- Everything with the same profile writes under one identity, so the record cannot
  prove that a person pressed the key. "Not known" in `results` means that something was
  recorded before this was kept, or not through this list. Who put an entry off is not kept.

## How it is stored

An entry is an `operator-request/v1` packet with procedure version
`agentops-todo/1`. Its request ID is derived from the key. Attempts, questions and
"not doing it" are progress events on the steps `do`, `ask` and `skip`; "partly done" is one on
`do`. A note may end with a row `[facts: ...]` for programs, which the pages leave out. Done is
`report-performed`, followed by an attestation if the profile has that right.
An entry that you left to its author stays open there, as progress on `skip`, until the author
takes it: a resolved request would tell waiting sessions that a person had approved it.
"Never" is `decline`, or without that right the reason on `skip` and withdrawn links.
A later entry with the same key is a new request.
