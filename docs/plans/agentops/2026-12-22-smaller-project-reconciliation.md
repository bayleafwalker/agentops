# Smaller-project reconciliation (AO-K05)

Status: evidence record, 22 December 2026, for agentops#2691 / roadmap activity
[AO-K05](2026-10-18-kaos-2028-roadmap.md). Revised 23 December 2026: the operator
directed that small projects be retained, not closed. Outctl was closed, and its
concepts later proved useful elsewhere. That direction replaces the estate
evolution plan's requirement (EE-22, EE-22f, EE-22i) to close idle projects
explicitly. Revised 25 December 2026: owners, source states and field evidence
were checked again, and each row now leads to an owner plan, a tracker item or,
for FlowLab, the owner's decision ADR-0001.
This is not a work tracker, and nothing was closed or archived.

It covers EE-19 and EE-22a..j of the
[estate evolution plan](2026-10-17-estate-evolution-plan.md), whose planned work
and acceptance text otherwise still applies. EE-20, EE-21 and EE-23 map to other
activities in the roadmap.

## How to read it

- Source was read at each repository's default branch, confirmed current against
  its remote on 2026-12-25. Tracker state is the served Sprintctl state that day.
- The "Field evidence" column says "None" where there is none. What only source
  tests, CI or publication show stands in the source column.
- "Register" is the [Vuoro disposition register][reg], reviewed 2026-09-17.
- "Field evidence" means a physical, play or real-user result. Tests, fixtures,
  simulators, CI and agent-driven browser runs never count as field evidence.
- *Maintain* keeps the current scope; *integrate* moves the requirement into
  another owner's activity; *retain* keeps an idle project, its history and its
  open items as they are, with no work expected and nothing revived by it.
  The Decision column holds what was decided on 23 December; *retain* is the
  operator's direction. Two decisions changed on 25 December:
  `datacluster-template` has its own plan, because the Datacluster owner plan
  does not mention it, and `cluster-rebootstrap` goes through appservice#2935,
  because the AS-K02 plan does not mention it. No row is decided as *adopt*,
  which would need field evidence.

## Resolution by row

| Row | Resolves to | Source state | Field evidence | Decision |
| --- | --- | --- | --- | --- |
| EE-19 Bindery | Owner plan: [ERH-006][erh], `pending` | ERH-001..005 and 007 implemented; `ec3149f`, 2026-12-24, CI passed. Adapter bot results are simulator output | One two-client run, 2026-08-25, before durable IDs. ERH-006 has not run | **Maintain** (register: `hold`) |
| EE-22a Scribectl | SC-K01, SC-K02 ([owner plan][sc]); scribectl#1420, #2687, both pending | `0e9a082`, 2026-12-24, CI passed | The routed fill, authored and judged by the writer, is still pending. Listening experiments to 2026-11-20 do not replace it | **Maintain** |
| EE-22b CV Studio | [Owner plan][cv] | `911640e`, 2026-12-24, CI passed; v0.12.0 released 2026-12-22. The scripted walkthrough uses a sample CV | None: no nontechnical person observed | **Maintain** |
| EE-22c Public guides | [Owner plan][pub] in `kotona.app` | `7bc955e`, 2026-12-24. Published by its main branch | None: no reader observed using the entry path | **Maintain** |
| EE-22d Browser Workbench / HostProto | BW-K01, browser-workbench#2690, pending; supplier-swap conformance through VU-K10 | `f70b255`, 2026-12-24, CI passed. [CV Studio editor debugging][bwc] is the first named consumer. The [delivery note][bw] records 102 checksum mismatches | None: the consumer run is agent-driven | **Maintain** Browser Workbench; **retain** the HostProto family for its protocol and checksum lessons (register: `retired` from Vuoro scope) |
| EE-22e Acceptance Lab / Counterfactual Ops | AL-K01, done; AL-K02, acceptance-lab#2686, open ([owner plan][al]); S3 below for Counterfactual Ops | `c181000`, 2026-12-24; `87e9eb1`, 2026-12-24; CI passed on both | One past Homelab Analytics decision compared ([report][alr]): **inconclusive**, 1 of at least 29 independent units | **Integrate** both into AL-K02 |
| EE-22f FlowLab | Owner decision: [ADR-0001][fl], 2026-08-20; register: `frozen` | `d18ef63`, 2026-09-17. Two measurable recorded sessions against a gate of ten: **unmeasurable** | None: neither adopted nor rejected | **Retain** ADR-0001, the event model and the ten-session gate; S4 keeps the question |
| EE-22g Box, templates, fleet composition | Box: [owner plan][box], 14 open tracker items. Others: table below | Box `f205fe7`, 2026-09-17; services are README files only | None: no consumer or reconciliation shown for Box or the two cluster templates | Split; see below |
| EE-22h Rack-parts | Owner plan: `PLAN.md` in the private `rack-parts` repository | Design unchanged since 2026-10-17 | None: no print, fit or load result recorded | **Maintain** the design unchanged |
| EE-22i q-spec, unused pilots | q-spec's successors are in the table below. The other pilots need none: they are retained under their register entries | The q-spec remote is empty | None | **Retain** |
| EE-22j Retired lineage | Callers and residue: agentops#2752 (EC-19), open. References: [dispatcher runbook][disp], [Outctl decision][out] | `42649f1`, 2026-10-17; `0a32bb8`, 2026-11-17. Register: cockpit, dispatcher and Outctl all `retired` | None: running hosts were not surveyed | **Retain** the runbooks, decisions and concepts as reference; nothing is revived |

### EE-22g and EE-22i members

The rows do not list their members. These are the repositories found that fit.

| Repository | Finding and successor | Decision |
| --- | --- | --- |
| `box` | No service, contract or package change since the first scaffold (`617420b`, 2026-03-29) | **Retain** the party → catalog → order design and its 14 open items; if a consumer appears, prove that slice first |
| `homelab-gitops-template` | [Owner plan][gt]. Validation passed at `8ced46a`, 2026-09-17; no reproducible use recorded | **Maintain**; prove one clean-copy bootstrap |
| `datacluster-template` | [Owner plan][dt]. Its status page described an old cluster as operational and is now marked as history | **Maintain**; prove one clean copy without creating servers |
| `cluster-rebootstrap` | `7345af4`, 2026-09-17. Successor: appservice#2935, open, which attaches its evidence to this tool's promotion flow | **Integrate** through appservice#2935 |
| `sprintctl-bootstrap-template`, `sprintctl-orchestrator` | Archived on GitHub; register: `retired` | **Retain** archived; bootstrap and orchestration patterns |
| `q-spec` | Empty remote. An unversioned local copy holds four tool specifications; three are marked superseded (2026-12-06), the kctl one is not. Successors: Sprintctl's own contracts, and agentops#2752 for the kctl, actionq and dispatcher surfaces | **Retain** all four, including the kctl one; two bundles from 2026-08-20, one of them reviewed, are kept in the workspace artifacts on one host |
| `cluster-alignment-mvp` | `27f4480`, 2026-08-20; register: `frozen` until given a Git home or retired. It now has one | **Retain** the mapping as reference |
| `vuoro-takeover-experiment` | Empty remote; register: `frozen`, verdict reached | **Retain** the verdict; the empty remote does no harm |

## Successor requirements

S1 (CV Studio), S2 (public guides) and S5 (Rack-parts) moved to the owner plans
in the table on 25 December. S3 and S4 have no owner plan of their own. This
section and the original EE row are their plan of record.

- **S3, Counterfactual Ops.** AL-K02 now names it as an experiment-only method
  in one of its two campaigns, using a real Vuoro or household outcome as EE-22e
  requires.
- **S4, flow measurement.** ADR-0001's next step, explicit session, blocker and
  verification events, stays with the retained FlowLab; AO-K02 does not cover it.
  It resumes only if someone wants the answer. The ten-session and
  other pre-registered gates stand. The register's looser wake condition (more
  than two sessions) permits a re-run, not an adopt decision.

## Gaps

- ERH-006 has no served tracker item; the Bindery items cover other work. Its
  owner names a Windows host, an owned game copy and spawner provenance as the
  blockers ([assessment][erh7], 2026-08-26).
- EE-22j asks for stale guidance to be removed. `project.toml` no longer places
  the cockpit UI in `apps/web`. `docs/ecosystem.md` still describes the
  cockpit, as history, with retirement notices on its two main sections.
- The dispatcher repository may be deleted only when its consumer inventory is
  empty and the package is uninstalled everywhere. That is unverified.
- Could not check: tracker state for FlowLab and the two cluster templates (no
  tracker identity marker); running hosts; physical parts. Repositories with no
  matching plan text may still have private notes.

[reg]: https://github.com/bayleafwalker/vuoro/blob/339c756/docs/direction/disposition-register.yaml
[erh]: https://github.com/bayleafwalker/bindery-core/blob/ec3149f/docs/roadmap/post-ra2-hardening.yaml
[erh7]: https://github.com/bayleafwalker/bindery-core/blob/373ee0f/docs/assessments/2026-08-26-erh-007-second-runtime.md
[sc]: https://github.com/bayleafwalker/scribectl/blob/0e9a082/docs/plans/2026-10-18-kaos-roadmap.md
[bw]: https://github.com/bayleafwalker/browser-workbench/blob/f70b255/DELIVERY.md
[bwc]: https://github.com/bayleafwalker/browser-workbench/blob/f70b255/docs/CONSUMER_CV_STUDIO.md
[al]: https://github.com/bayleafwalker/acceptance-lab/blob/c181000/docs/plans/2026-10-18-kaos-roadmap.md
[alr]: https://github.com/bayleafwalker/acceptance-lab/blob/c181000/campaigns/2026-12-23-outcome-learning/report.md
[cv]: https://github.com/bayleafwalker/cv-studio/blob/main/PLAN.md
[pub]: https://github.com/bayleafwalker/kotona.app/blob/main/docs/plans/public-guides.md
[gt]: https://github.com/bayleafwalker/homelab-gitops-template/blob/main/docs/plan.md
[dt]: https://github.com/bayleafwalker/datacluster-template/blob/main/docs/plan.md
[fl]: https://github.com/bayleafwalker/flowlab/blob/d18ef63/decisions/ADR-0001-flow-capacity.md
[box]: https://github.com/bayleafwalker/box/blob/f205fe7/docs/architecture/implementation-plan.md
[disp]: https://github.com/bayleafwalker/actionq-dispatch/blob/42649f1/docs/runbook.md
[out]: https://github.com/bayleafwalker/outctl/blob/0a32bb8/docs/DISCOVERY_KILL_2026-08-16.md
