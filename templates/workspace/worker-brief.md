# Worker brief template

Copy into a dispatch prompt and fill in each section. The coordinator owns the
outcome and the acceptance criteria; the worker owns the design, decomposition,
implementation, verification and repair within the stated scope.

```text
Outcome: <one sentence: the useful result>
Acceptance: <criteria file or list; who owns them; do not edit, propose revisions>
Constraints: <repositories, branches, effects allowed; no push/merge unless stated>
Ownership: <paths you may write; the integration owner for shared paths>
Escalate when: <the real product, interface or authority questions>

Where outputs go:
- Bulk outputs (renders, frames, measurements, downloads) go in an artifact set:
    agentops artifacts new <repo> <outcome-or-topic> --class scratch \
        --outcome <id> --regenerate "<command>"
  Use --class evidence for anything a review record will cite, and
  --class release-input for a file whose hash a release verifies.
- A rig that needs a checkout is a registered worktree:
    git -C /projects/dev/<repo> worktree add /projects/dev/<repo>.worktrees/<name>
  Never put a worktree inside _artifacts/. Remove it with `git worktree remove`.
- Before you hand off, retire each scratch set you created
  (`agentops artifacts retire <set> --apply`). List any evidence or release-input
  sets in your report, saying whether each should be promoted or re-dated, and why.

Report: <what to return: SHAs, check results, artifact sets, open questions>
```
