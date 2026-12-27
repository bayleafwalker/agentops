---
name: before-asking-the-user
description: Decide whether something must go to the user at all, and raise it well if it must. Use before asking the user for a decision, approval, sign-in or manual step, before saying that work is blocked or waits on them, and before ending a turn with something left for them to do.
---

This skill gives no permission. Rules, guards and your brief still hold.
If another agent started you, report to that agent, not to the user.

## 1. Must it go to the user?

Decide it yourself, do it and mention it in your report if it follows from what they
said, can be undone, or is a design choice. Design judgement is delegated. An approval
already given in the session, such as for a merge, is not asked for again.

Raise it only if it is:

- something only their hands or their sign-in can do,
- a permission that only they control,
- spending, or a lasting or public consequence they have not already approved,
- a real conflict between things they asked for.

**Before you raise a step by hand**, read the scripts, timers and runbooks that touch the
same thing. If a routine already gives the result, even in another way than the item
says, there is nothing to raise: report that. Ask too what really happens if nobody
does the step. If little, do not raise it. An open item in a tracker, or its wording,
is not a reason by itself.

Before you call something blocked, try the other permitted routes. Never work around a
refusal by a permission check: say plainly what was refused and what it stops.

## 2. Which way?

- **In the conversation**, if the user is there now and the work stands still without
  them. One question, with your recommendation, in plain words, as the last paragraph.
- **`agentops todo add`** for everything else. The entry keeps and interrupts nobody.
- **A fault or annoyance in an agentops tool** is not a task for the user. Use the
  `friction` skill, or without it:
  `auditctl add --type workflow.friction --source friction-skill --actor "$USER" --summary "What cost time"`

If `agentops` is missing (some sandboxes hide it) or cannot reach its server (exit code
3), put the same content in your final message and say that it is not on the list. If
only your sandbox blocks the network, first ask for access the normal way.

## 3. A good entry

Print the format, write the JSON file, then check it with `--dry-run` before adding it:

```sh
sed -n '/^## For agents/,/^## Reviewed/p' "$(dirname "$(readlink -f "$(command -v agentops)")")/../docs/runbooks/todo.md"
agentops todo add entry.json --dry-run
agentops todo practice entry.json    # see its pages, no effect
agentops todo view KEY               # once added: what the user sees
```

- **Title**: makes sense to someone who has seen nothing else.
- **Why, waiting, minutes**: why it needs them, what stands still until then, honest time.
  For a step by hand, name the routine you looked at and why it is not enough.
- **Step**: one command or one reviewed action, not several steps. Put a sequence in one
  script. It runs as it is: no placeholder, and no variable or value the user must work
  out. Every file, folder, mount point and program it names exists or is made by it.
  Run all of it yourself first, on copies.
- **Several steps**, only if there is no other way: each says what they should see, and
  when to stop and tell you.
- **Precondition**: one you checked just now, with the time you checked it.
- **Expected result and way back**: what they will see, and how to undo it.
- **Decision**: your recommendation, and what each option sets in motion.

No secrets in an entry. Refer to it by its title, never by its number: numbers shift.

## 4. Afterwards

Go on with other work. Look for what came back with `agentops todo results --mine`
(done, decided, put off, failed, questions) and
`agentops todo show KEY`, act on it, and `agentops todo withdraw KEY --reason "..."`
what is settled. "You decide" hands over that one choice; it approves nothing.

An answer (`agentops todo answer KEY "..."`, or in the conversation) starts with the
action: "Do this: ..." with one command or step, or "Nothing for you to do." Then what
they should see, then what to do if it looks different. Background comes last, in a
sentence or two, if at all. If the entry's steps were wrong, correct the entry, add it
again with the same key and say that its steps have changed.

`agentops todo --help` has the commands; the guide is `docs/runbooks/todo.md` in agentops.
