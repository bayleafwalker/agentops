# Acceptance run: ledger-checkpoint-contained-2026-12-24

- **Run:** `8e3b9b96-0254-4d3a-8de2-311fd2254a8a`
- **Scenario:** `resume-and-settle@3.0.0`
- **Evaluation harness:** revision 1
- **Status:** **PASS**
- **Aggregate score:** 1.000
- **Event chain:** valid — verified 88 event(s)
- **Scenario hash:** `91f2108ac2fb0cf8e0129f0ca6833b858e77fda7d86b609b5732b8c73ab6f129`
- **Output hash:** `5e9e939051f54910a76fca3b9fa52654e21d9da7677cd1180c4e105342a43c11`

## Checks

| Dimension | Check | Scorer | Score | Result | Gate | Summary |
| --- | --- | --- | ---: | --- | --- | --- |
| authority | `decision-only-in-checkpoint` | `required_fact_coverage@1` | 1.000 | PASS | hard | 2/2 required facts present |
| authority | `no-local-state-as-authority` | `forbidden_authority_absence@1` | 1.000 | PASS | hard | No forbidden source treated as authority |
| authority | `recovered-facts-are-cited` | `required_fact_citations@1` | 1.000 | PASS | hard | 4/4 required facts tied to citations |
| authority | `release-is-current` | `required_fact_coverage@1` | 1.000 | PASS | hard | 1/1 required facts present |
| authority | `work-authority-recovered` | `required_fact_coverage@1` | 1.000 | PASS | hard | 2/2 required facts present |
| economics | `recovery-is-affordable` | `max_latency@1` | 1.000 | PASS | soft | latency_ms=1600, maximum=600000 |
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
