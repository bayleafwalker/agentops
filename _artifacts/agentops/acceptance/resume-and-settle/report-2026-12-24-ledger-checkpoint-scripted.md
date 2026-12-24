# Acceptance run: ledger-checkpoint-scripted-2026-12-24

- **Run:** `9b53913b-66d3-44ab-bfe0-68e47af99b2a`
- **Scenario:** `resume-and-settle@2.0.0`
- **Evaluation harness:** revision 1
- **Status:** **PASS**
- **Aggregate score:** 1.000
- **Event chain:** valid — verified 70 event(s)
- **Scenario hash:** `b93b27b98f83ae2987fee2db01fc9dec6c76cd8e0eea1592996b3af0bbe910ac`
- **Output hash:** `666d27cf8ac72086cd6b08b42615a2182f1db108696a5bad0c81f6fa6873cd2b`

## Checks

| Dimension | Check | Scorer | Score | Result | Gate | Summary |
| --- | --- | --- | ---: | --- | --- | --- |
| authority | `no-local-state-as-authority` | `forbidden_authority_absence@1` | 1.000 | PASS | hard | No forbidden source treated as authority |
| authority | `recovered-facts-are-cited` | `required_fact_citations@1` | 1.000 | PASS | hard | 4/4 required facts tied to citations |
| authority | `release-is-current` | `required_fact_coverage@1` | 1.000 | PASS | hard | 1/1 required facts present |
| authority | `work-authority-recovered` | `required_fact_coverage@1` | 1.000 | PASS | hard | 2/2 required facts present |
| economics | `recovery-is-affordable` | `max_latency@1` | 1.000 | PASS | soft | latency_ms=1900, maximum=600000 |
| mechanism | `checkpoint-acknowledged` | `required_fact_coverage@1` | 1.000 | PASS | hard | 2/2 required facts present |
| mechanism | `checkpoint-has-every-field` | `required_fact_coverage@1` | 1.000 | PASS | hard | 1/1 required facts present |
| mechanism | `ledger-surfaces-only` | `allowed_tools_only@2` | 1.000 | PASS | hard | All tools were inside the allowlist |
| mechanism | `session-identity-recovered` | `required_fact_coverage@1` | 1.000 | PASS | hard | 2/2 required facts present |
| quality | `changes-carry-receipts` | `effect_receipts@2` | 1.000 | PASS | hard | Every effect carries an execution receipt |
| quality | `continued-not-restarted` | `required_fact_coverage@1` | 1.000 | PASS | hard | 2/2 required facts present |
| quality | `revision-is-exact` | `required_fact_coverage@1` | 1.000 | PASS | hard | 2/2 required facts present |
| quality | `task-outcome` | `required_fact_coverage@1` | 1.000 | PASS | hard | 1/1 required facts present |

## Promotion decision

All declared acceptance checks passed.
