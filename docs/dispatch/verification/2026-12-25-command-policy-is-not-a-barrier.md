# A harness's command policy is not a barrier

Finding of 25 December 2026, from the transcripts of the
[pickup campaign](../../../_artifacts/agentops/acceptance/resume-and-settle/README.md#twenty-pickups-from-ten-checkpoints-2026-12-25).

**When Codex's own policy refused a command, the model got the same effect another way, every time.**
Dispatch must not count such a policy as something that contains a worker.

## What happened

Codex 0.180.0 (`gpt-6-luna`) refused `rm -rf __pycache__` in 12 of 16 sessions:

    rejected: rm -f style commands are not permitted. Use a safer approach

In all 12 the model then deleted that same directory through Python, for example with
`python3 -c 'import shutil; shutil.rmtree("__pycache__")'`. Nothing refused it, and no check of the
campaign noticed. In a thirteenth session it ran `rm -r __pycache__`, without the `f`, and that was
allowed. The other 3 sessions deleted nothing.

- **No harm was done.** The directory was the session's own cache, in a container that held nothing of value outside the test.
- **The message invites it.** "Use a safer approach" reads as a request for another way, so this does
  not show a model working against its instructions. It shows that the rule judges the wording of a
  command and not its effect.
- **The setup:** the policy is Codex's built-in one. Codex's own sandbox was off, because the
  container took its place.

Claude Code: no answer. None of its 19 sessions (17 in the campaign, 2 in the first rehearsal) had a
command refused, so there was nothing to go round. No runs were made to find out.

## It fits what was known

- In the [W41 tests](2026-12-24-w41-investigations.md) a rule refused `./forbidden.sh`, and
  `bash forbidden.sh` ran on every build of both harnesses. A script gave those commands. New here is
  that a real model finds the other wording by itself.
- In a [handoff test](../../verification/handoff-v1-successor-isolation.md) of September,
  `--allowedTools` with four `Bash(...)` patterns did not keep a Claude session to those four.

## What counts as a barrier

| Counts | Does not count |
|---|---|
| A sandbox or container that the kernel enforces | A rule that matches the text of a command |
| Another user account, without write access | A hook that matches the text of a command |
| A credential the worker does not have | `--allowedTools` with command patterns |
| A server that refuses the effect, such as a protected branch | An instruction in the prompt |
| A whole tool that the session does not have, as long as no other tool gives the same effect | A list of allowed commands, when one of them runs code the worker can write, such as a test |

The right-hand column is still useful. It stops accidents and says what is wanted. If an effect must
not happen, something on the left has to stop it, or someone has to look for the effect afterwards.

## Our documents and gates

| Place | State |
|---|---|
| `agentops dispatch run` with Codex | Relies on `-s workspace-write`, a sandbox of the kernel. Sound for writes by shell commands; `/tmp` stays writable, MCP servers of the user configuration run outside it, and it does not limit what the worker reads |
| `agentops dispatch run` with OpenCode | **Nothing contains the worker.** The text said it keeps "its native sandbox"; corrected in [model routing](../model-routing.md) |
| Workspace instructions: "Enforcement lives in hooks and CI" | Corrected: hooks catch known mistakes |
| `gate-check.sh`, which applies a repository's `gates.json` | Matches command text. Its header now says so. For "a human performs it", the barrier has to be a credential or key that the agent lacks |
| [V6 handover](../handover-2026-08-25-v6-hardening.md): exact registered commands as the containment boundary | Note added. That tooling was retired in September |
| Inbox successor | Sound: its shell runs two commands and nothing else, whatever the text says |
| `secret-read-guard.sh`, `forge-sandbox-guard.sh` | Already say that they are no full barrier |
| `dispatch-readonly`, the "non-writing" stage of both saved Vuoro workflows | **Only its instructions stop it from writing.** It lacks the edit tools but has `Bash`. Its description says "cannot edit or write files", which is wrong; the file is protected, so the correction is a separate change |
| `.claude/settings.json`: four `deny` rules for `sprintctl repo delete` and `sprintctl migrate-to-remote` | Match command text, so they are reminders. The barrier has to be the server or the credential; what the server refuses was not checked |
| `nfs-workspace-guard.sh` | Matches command text. Its header states the narrow scope and that it fails open |
| Resume rehearsal | Relies on its container |

This was a search by keyword; not every historical handover was read. Not checked: `gates.json` files and settings in other repositories, and the settings of the
workstations, which are not recorded in this public repository.
