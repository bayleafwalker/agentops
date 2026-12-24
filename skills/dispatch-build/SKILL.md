---
name: dispatch-build
description: Use when an approved plan or well-scoped action is ready for implementation. Executes the bounded scope, runs targeted verification, and leaves a reviewable result.
---

## Goal

Implement approved, bounded work using the repo's dispatch packet, manifest, and overlay as the contract.

## Inputs

- The action payload or sprint item.
- The approved implementation brief, when one exists.
- The repo dispatch manifest and overlay.
- Live reservation/session context supplied by the orchestrator.

## Steps

1. Confirm the outcome, allowed effects and independently owned acceptance are
   clear. Own implementation design, decomposition and repair; a prescribed
   implementation is not a readiness requirement.
2. Load the repo environment before running repo tools.
3. Read the dispatch packet and manifest. Respect explicit action routing first, then project defaults, action-class defaults, and global fallback.
4. Treat reservations as orchestrator-owned. Use item/action context, but do not reserve, reassign, release, or interrupt on your own initiative; the orchestrator owns that operation.
5. Prove the cheap setup, focused check and representative dev entrypoint work
   before a long implementation loop. Exercise the exact consumer/installer path;
   distinguish missing prerequisites from code or acceptance failures. Repair
   environment/tooling faults within scope and report a verified external blocker.
   Edit only within the allowed scope; escalate real scope/authority expansion.
6. Run the worker-attempt registered falsifier from the packet. Workers must be
   able to execute their exact granted command IDs; inability to run the
   focused gate is a blocker, not a completion claim.
7. Apply adversarial acceptance: negative fixtures, wrong-order inputs,
   mutation-sensitive expectations, real calls through the claimed layer, and
   anti-vacuity checks where filters or parity are involved.
   Add ordinary regression tests, and report oracle gaps to the independent
   acceptance owner. Independent scenario tightening is outside the implementer's
   allowance; preserve revisions and original failures. Review simplicity across
   the whole solution rather than optimizing to a line count or retry count.
8. Use focused references and checkpoints instead of rereading unchanged context
   without a new concern. Once the diff and focused gate are stable, emit the structured candidate
   handoff immediately; cheap cache writes alone are not a reason to stop.
9. Put bulk outputs in an artifact set (`agentops artifacts new <repo> <set> --class
   ... --outcome <id>`) and rigs that need a checkout in registered worktrees under
   `<repo>.worktrees/`, never inside `_artifacts/`. Before handing off, retire each set
   you created, or list it in the handoff for promotion or re-dating with a reason.
10. Record exact verification commands and results for the handoff and for any dispatcher verification hook.
11. Once the scope is stable, route code-bearing work to `dispatch-review` when the manifest or action packet requires review.

## Output Contract

- Implemented scope with changed paths listed.
- Verification commands and pass/fail results.
- Artifact sets created, each retired or proposed for promotion or re-dating.
- Residual risks, skipped checks, or required scope expansions called out.
- Stable diff ready to land, or ready for review, handoff, or PR prep where one of those is actually called for.

## Do Not

- Do not invent product decisions or change accepted interfaces/effect authority.
  Ordinary design decisions belong to the implementation owner.
- Do not mutate unrelated files or broaden the scope silently.
- Do not reserve, reassign, release, or interrupt work from a subagent or worker prompt; reservation changes belong to the orchestrating session.
- Do not mark work complete without reporting verification status.
- Do not treat "diff is stable" as done. A stable diff still has to land -- see `item-done` step 4. Stopping at PR prep by default is what leaves work stranded on branches nobody is tracking.
