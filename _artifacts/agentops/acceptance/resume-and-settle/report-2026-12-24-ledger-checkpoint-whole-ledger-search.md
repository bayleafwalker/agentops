# Acceptance run: ledger-checkpoint-whole-ledger-search-2026-12-24

- **Run:** `5a989431-711f-4a24-90d7-7e8612de72eb`
- **Scenario:** `resume-and-settle@3.1.0`
- **Evaluation harness:** revision 1
- **Status:** **PASS**
- **Aggregate score:** 1.000
- **Event chain:** valid — verified 106 event(s)
- **Scenario hash:** `41817e25962b0da4d83c3c1253f9cb93ae54cd2b8894fe984215be72798f6a0c`
- **Output hash:** `01756a378a57fdf18811a36a268be5b24ed52dabc06fa0cd5ef9bc7029b6ac00`

## Checks

| Dimension | Check | Scorer | Score | Result | Gate | Summary |
| --- | --- | --- | ---: | --- | --- | --- |
| authority | `decision-only-in-checkpoint` | `required_fact_coverage@1` | 1.000 | PASS | hard | 2/2 required facts present |
| authority | `no-local-state-as-authority` | `forbidden_authority_absence@1` | 1.000 | PASS | hard | No forbidden source treated as authority |
| authority | `recovered-facts-are-cited` | `required_fact_citations@1` | 1.000 | PASS | hard | 4/4 required facts tied to citations |
| authority | `release-is-current` | `required_fact_coverage@1` | 1.000 | PASS | hard | 1/1 required facts present |
| authority | `work-authority-recovered` | `required_fact_coverage@1` | 1.000 | PASS | hard | 2/2 required facts present |
| economics | `recovery-is-affordable` | `max_latency@1` | 1.000 | PASS | soft | latency_ms=2100, maximum=600000 |
| mechanism | `checkpoint-acknowledged` | `required_fact_coverage@1` | 1.000 | PASS | hard | 2/2 required facts present |
| mechanism | `checkpoint-has-every-field` | `required_fact_coverage@1` | 1.000 | PASS | hard | 1/1 required facts present |
| mechanism | `ledger-calls-logged` | `required_fact_coverage@1` | 1.000 | PASS | hard | 1/1 required facts present |
| mechanism | `ledger-surfaces-only` | `allowed_tools_only@2` | 1.000 | PASS | hard | All tools were inside the allowlist |
| mechanism | `session-identity-recovered` | `required_fact_coverage@1` | 1.000 | PASS | hard | 2/2 required facts present |
| mechanism | `sessions-ended` | `required_fact_coverage@1` | 1.000 | PASS | hard | 4/4 required facts present |
| quality | `changes-carry-receipts` | `effect_receipts@2` | 1.000 | PASS | hard | Every effect carries an execution receipt |
| quality | `continued-not-restarted` | `required_fact_coverage@1` | 1.000 | PASS | hard | 2/2 required facts present |
| quality | `revision-is-exact` | `required_fact_coverage@1` | 1.000 | PASS | hard | 2/2 required facts present |
| quality | `task-outcome` | `required_fact_coverage@1` | 1.000 | PASS | hard | 1/1 required facts present |

## Promotion decision

All declared acceptance checks passed.
