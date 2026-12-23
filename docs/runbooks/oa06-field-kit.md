# OA-06 field qualification kit

Status: preparation aid for agentops#2730. This kit is a proposed cohort and
operator procedure. It records no owner admission, accepted threshold, runtime
qualification, or field result. No observation window has started. OA-03 and OA-04 remain
prerequisites. AO-K02 cohort owners must approve their task instances and
independent oracles before any window is registered.

> **Changed 23 December 2026.** OA-06 no longer needs this paired six-case trial;
> it is qualified on genuine operator actions as they arise (see
> [OA-06](../plans/agentops/2026-10-18-operator-actions.md)). The refusal checks,
> authority rules and what to capture during a run still apply. The case slots,
> paired arms and registration inputs below apply only if someone later wants to
> claim reduced burden. The earlier selection is void: vuoro#2051 was completed
> outside it.

## Frozen candidate case slots

Use the six IDs in
[oa06-field-companion.template.json](../plans/agentops/oa06-field-companion.template.json)
as paired case slots for baseline and candidate. The workflow and runtime slots
are fixed. Before admission, the domain owner fills each slot with one real,
representative task instance and freezes its requirements, source revision,
independent oracle, evaluator, and evidence references. A synthetic fixture or
component test cannot substitute for an admitted field case.

| Case ID | Workflow | Required oracle and refusal checks |
|---|---|---|
| codex-auth | Interactive authentication | Authentication completes only in its native flow. An unresolved approval or missing credential leaves work blocked and grants no authority. |
| codex-procedure | Multi-step operator procedure | A second operator can follow the packet without chat history. Wrong host, stale revision, partial failure, and uncertain effect each stop or require refresh/reconciliation. |
| codex-authorization | Explicit authorization decision | Decision is bound to the exact request and scope. Viewing, copying, deferring, or silence never grants it. |
| claude-auth | Interactive authentication | Same oracle as Codex, independently qualified for the Claude runtime arrangement. |
| claude-procedure | Multi-step operator procedure | Same task and refusal oracle as Codex, with runtime-specific access and continuation evidence. |
| claude-authorization | Explicit authorization decision | Same decision-scope oracle, checked through the Claude integration. |

For each workflow, preserve these adversarial outcomes in the case record:
requester session is dead; one of multiple dependants withdraws; target or
revision is stale; procedure fails partway through; source is unavailable;
resolution delivery is missed or duplicated; and another session completes the
work first. Record each as a required check with its own oracle reference and
result. Do not mark the whole case passed when a required negative check is
unknown.

## Minimum operator inputs before the window

Obtain and cite all of the following. Keep the candidate artifact in
status proposed-template-not-admitted until these are supplied and owners
have admitted the relevant cohort.

1. Owner-approved population, task instances, denominator, coverage, and
   admission references for the selected cohort.
2. Immutable requirements and independent oracle for every paired case, with
   named independent evaluator and evaluated revision.
3. Baseline and candidate ExperimentRecord IDs and revision references.
4. Named threshold owner, dated per-metric thresholds, claim rule, and
   comparison registration time. Thresholds here are deliberately empty.
5. Two separately qualified runtime arrangements and their supported setup,
   access, support contact, upgrade/rollback procedure, and export procedure.
6. Observation start and end. Register the population, comparison, and all
   thresholds no later than the start. Never backdate registration.

The existing checker requires complete paired observations and all required
claim thresholds before it permits a claim. The OA-06 checker separately
requires a denominator and attention measures for each arm, an overnight start
from the current list, passing negative checks, and evidence for the disposition
of every affected work item. Field readiness and improvement authority are
separate. Neither report is proof of causality or owner acceptance.

## During and after each run

Start from the current shared request list after an overnight absence. Record
whether the operator completed the work from its packet alone, without
reconstructing a chat. Capture request IDs and revisions, work and session
links, timestamps, case/run IDs, outcome evidence, refreshes, failed attempts,
operator interventions, active operator minutes, human waiting time, and
post-resolution continuation delay. Capture unknowns and unsupported modes
explicitly. Exclude secrets and raw transcripts.

At the first return, compare each independently registered need with the
attention surface for its arm before any repair or reminder. In each field
case record `current_request.outcome` and a sanitized `evidence_ref` for the
comparison. Use `current` when the surface shows the relevant need with a
current target and revision, `missing` when an observed need has no current
match (including a stale-only match), or `unknown` when either side cannot
be checked. Preserve that initial observation even if a later refresh succeeds.
Count each of the six registered cases once per arm. A shared request can
cover multiple cases if each link is current. Duplicate prompts add no
coverage. Any unknown leaves the rate unset and prevents a coverage claim.
For earlier drafts, add the field to each case using contemporaneous evidence
or document why the result is unknown.

Create a measurement row from `case_template` for each case in each arm.
Copy `oa06_field.field_case_template` under `oa06_field.arms.<arm>.cases.<case_id>`
for the matching overnight observations. Use `success`, `failed` or `unavailable`
for the overnight outcome. Record each work disposition as `resumed` or
`continuation-ready`. The baseline also accepts `blocked` and `unavailable`.

Enter arm-level counts and minutes in the `oa06_field` section of the companion.
Attach source evidence for operator minutes, human wait, post-resolution delay,
stale requests, unnecessary requests, and repeated prompts. Each paired case
must document whether the overnight operator could start from the current
shared list. Candidate cases must succeed. Baseline cases may document failed
or unavailable outcomes with evidence so the baseline does not assume the
candidate capability already exists.
For every affected work item, record its work and request references, whether
it resumed or became continuation-ready, and evidence of that disposition.
Represent each required negative check individually with its oracle, evidence,
and pass/fail/unknown result. Unknown and failing candidate checks block field readiness. Both arms require dated observations within the registered window and matching revisions. Each candidate case requires independently verified success and observed use.

At close, reconcile every expected case in both arms. Report denominators,
coverage, stale and unnecessary requests, repeated prompts, human effort,
waiting and continuation delays, failures, and unknowns. Keep source
acceptance, independent correctness, actual use, escaped defects, and operator
burden as separate observations. Compare only after the owner has reviewed the
case results and the preregistered thresholds. Record retain, revise, or adopt
with reasons. Do not infer benefit from UI availability.

## Support, upgrade, rollback, and export

- **Setup and support:** use the release's documented native Claude and Codex
  setup for each qualified mode. Record release/version, host/workspace,
  owner contacts, known unsupported paths, and recovery steps in the run
  record. Escalate authorization or tenant-access failures to the owning
  service; do not broaden access to finish a case.
- **Upgrade:** record current and proposed release identifiers and the
  compatibility check for request packet, continuation packet, and stored
  progress. Pause admission during an incompatible change. Re-run the
  credential-free fixture checks before resuming.
- **Rollback:** record the owner-approved rollback trigger, previous release,
  restoration procedure, and evidence that open requests and progress remain
  readable. Never replay a protected operation as a rollback step. If owner
  approval or preservation evidence is absent, mark rollback procedure
  unknown and do not claim readiness.
- **Export:** export only the authorized, sanitized request and measurement
  records with stable IDs, revisions, timestamps, evidence references, and
  unknown states. Exclude secrets and raw transcripts. Record export scope,
  destination, retention, integrity check, and owner permission.

## Offline preflight

Run the new kit tests and inspect the starter with the existing read-only
measurement checker:

```sh
python3 -m unittest scripts.tests.test_oa06_field_kit
python3 scripts/outcome_measurement.py docs/plans/agentops/oa06-field-companion.template.json --json
python3 scripts/oa06_field_check.py docs/plans/agentops/oa06-field-companion.template.json
```

The starter must report not-preregistered and exit 2. That is the expected
result before owner admission and dated registration. These checks use no live
operator requests, credentials, or production endpoints.
The supplementary OA-06 checker also exits 2 on the blank starter. Its
successful report means only that supplied OA-06 evidence is structurally
complete. It always reports improvement_claim_authorized=false. Use the
existing outcome-measurement checker for the separately governed comparison
and claim gates.
