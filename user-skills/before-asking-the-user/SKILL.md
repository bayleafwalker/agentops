---
name: before-asking-the-user
description: Decide whether something must go to the user at all, and raise it well if it must, also through the list `agentops todo`. Use before asking the user for a decision, approval, sign-in, manual step or a sitting together, before saying that work is blocked or waits on them, and before ending a turn with something left for them to do.
---

This skill gives no permission. Rules, guards and your brief still hold.
If another agent started you, report to that agent, not to the user.

## 1. Must it go to the user?

Decide it yourself, do it and mention it in your report if it follows from what they
said, can be undone, or is a design choice. An approval already given is not asked for again.

Raise it only if it needs their hands, sign-in, taste or knowledge, a permission only they
control, spending or a lasting or public consequence not yet approved, or if two of their
wishes conflict. Try the other permitted routes first, but never work around a refusal by a
permission check: say what was refused and what it stops.

## 2. Which way?

- **In the conversation**: they are there now and the work stands still. One question, with
  your recommendation, as the last paragraph.
- **`agentops todo add`**: they are away, or it can wait. It interrupts nobody.
- **Not on the list**: what you can do yourself; a question while they are present; what a
  timer, backup or runbook already does (read those first); reports and news; work that
  merely exists in a tracker; anything where little happens if nobody does it.
- **A fault in an agentops tool**: use the `friction` skill.

If `agentops` is missing or cannot reach its server (exit code 3), put the same content in
your final message and say that it is not on the list. If only your sandbox blocks the
network, first ask for access the normal way.

## 3. Which kind of entry?

| Kind | Good | Bad |
| --- | --- | --- |
| Step (`hands`, `sign`, `sign-in`, `look`) | "Publish 0.4.0": one command that you tried on a copy, what they will see, the way back | "Set up the tool": seven steps, `--card CARD`, "create the config file", "ask an agent to check" |
| `decide` | "Which herb beside the basil?": 2 to 6 options, what each sets in motion, one recommended | "How shall we go on?", or a choice you could make and undo |
| `session` | "Write the first scene together, 45 min": why them, what to have ready, a good end, the command that opens it | The same as steps with "approve what you see"; or a session because you did not prepare |

- **Step**: one command or reviewed action that runs as it is: no placeholder, everything it
  names exists. Put a sequence into one script. Never describe a command only in words. A step for the hands, such as
  swapping a disk, needs no command.
- **Session**: for what they must sit down for, even if it is vague: creative work, a first
  try, a talk about direction. Do all the preparation first. It has no steps; `open`
  is the one command for the right place, such as `claude --resume ID`.
- **All**: a title that makes sense alone and fits one row, `waiting` in a few words (the list shows
  it as "Frees: ..."), honest minutes, no secrets. What you say you
  checked, you checked just now.

```sh
agentops todo add --example session > entry.json   # or: steps, decide, action
agentops todo add entry.json --dry-run             # says what is wrong and what to do instead
agentops todo practice entry.json                  # see its pages, no effect
```

## 4. Afterwards

Go on with other work. `agentops todo results --mine` shows what came back and what to do
next; `agentops todo log KEY` is the lasting record. Take off what is settled with
`agentops todo withdraw KEY --reason "..."`. "You decide" hands over that one
choice; it approves nothing. "Partly done" stays with the user: do what you can of the rest.

Take a question with `agentops todo pick KEY` first, so that nobody else answers it too. An
answer (`agentops todo answer KEY "..."`, or in the conversation) starts with the action:
"Do this: ..." with one command, or "Nothing for you to do." Then what they should see, then
what to do if it looks different. If the steps were wrong, correct the entry, add it again
with the same key and say so. Call an entry by its title or key, never by its number.

The guide is `docs/runbooks/todo.md` in agentops.
