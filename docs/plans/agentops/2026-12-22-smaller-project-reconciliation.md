# Smaller-project reconciliation (AO-K05)

Status: evidence record, 22 December 2026, for agentops#2691 / roadmap activity
[AO-K05](2026-10-18-kaos-2028-roadmap.md). Revised 23 December 2026: the operator
directed that small projects be retained, not closed. Outctl was closed, and its
concepts later proved useful elsewhere. This replaces the estate evolution
plan's requirement (EE-22, EE-22f, EE-22i) to close idle projects explicitly.
This is not a work tracker, and nothing
was closed, archived, published or deployed.

It covers EE-19 and EE-22a..j of the
[estate evolution plan](2026-10-17-estate-evolution-plan.md), whose planned work
and acceptance text otherwise still applies. EE-20, EE-21 and EE-23 map to other
activities in the roadmap.

## How to read it

- Source was read at each repository's default branch, confirmed current against
  its remote on 2026-12-22. Tracker state is the served Sprintctl state that day.
- "Register" is the [Vuoro disposition register][reg], reviewed 2026-09-17.
- "Field evidence" means a physical, play or real-user result. Tests, fixtures,
  simulators, CI and agent-driven browser runs never count as field evidence.
- *Maintain* keeps the current scope; *integrate* moves the requirement into
  another owner's activity; *retain* keeps an idle project, its history and its
  open items as they are, with no work expected and nothing revived by it.
  No row is recommended for *adopt*, which would need field evidence.

## Resolution by row

| Row | Resolves to | Source state | Field evidence | Recommendation |
| --- | --- | --- | --- | --- |
| EE-19 Bindery | Owner plan: [ERH-006][erh], `pending` | ERH-001..005 and 007 implemented; `373ee0f`, 2026-12-06, CI passed | One two-client run, 2026-08-25, before durable IDs. ERH-006 has not run. Adapter bot results are simulator output | **Maintain** (register: `hold`) |
| EE-22a Scribectl | SC-K01, SC-K02 ([owner plan][sc]); scribectl#1420, #2687, both pending | `7157388`, 2026-12-06 | The routed fill, authored and judged by the writer, is still pending. Listening experiments to 2026-11-20 do not replace it | **Maintain** |
| EE-22b CV Studio | Successor: S1 below. The owner has requirements but no plan or tracker item | `8e8c5c3`, 2026-11-10. **Main CI fails**: Playwright does not support the runner's Ubuntu 26.04 | None. The scripted walkthrough (`89bdd7d`, 2026-10-17) used a fixture | **Maintain** |
| EE-22c Public guides | Successor: S2 below; source is `kotona.app` | `01d365c`, 2026-12-21. The live site reports the same revision | Publication confirmed. No reader has been observed using the entry path | **Maintain** |
| EE-22d Browser Workbench / HostProto | BW-K01, browser-workbench#2690, pending; supplier-swap conformance through VU-K10 | `c990df6`, 2026-11-10. [Delivery note][bw] records 102 checksum mismatches and no current native run | None: no named consumer workflow | **Maintain** Browser Workbench; **retain** the HostProto family for its protocol and checksum lessons (register: `retired` from Vuoro scope) |
| EE-22e Acceptance Lab / Counterfactual Ops | AL-K01, AL-K02 ([owner plan][al]); S3 below for Counterfactual Ops | `fddbab2`, 2026-10-18; `10b27f0`, 2026-10-20 | None: no real Vuoro or household outcome compared | **Integrate** both into AL-K02 |
| EE-22f FlowLab | Owner decision: [ADR-0001][fl], 2026-08-20; register: `frozen` | `d18ef63`, 2026-09-17 | Two measurable sessions against a gate of ten: **unmeasurable**, neither adopted nor rejected | **Retain** ADR-0001, the event model and the ten-session gate; S4 keeps the question |
| EE-22g Box, templates, fleet composition | Box: [owner plan][box], 14 open tracker items. Others: table below | Box `f205fe7`, 2026-09-17; services are README files only | None: no consumer or reconciliation shown for Box or the two cluster templates | Split; see below |
| EE-22h Rack-parts | Successor: S5 below. The owner has a build guide, no plan | `7bc3748`, 2026-10-17 (private repository) | None: no print, fit or load result recorded | **Maintain** the design unchanged |
| EE-22i q-spec, unused pilots | Successors: the tool owners' own contracts; table below | The q-spec remote is empty | Not applicable | **Retain** |
| EE-22j Retired lineage | Register: cockpit, dispatcher and Outctl all `retired`; [dispatcher runbook][disp]; [Outctl decision][out] | `42649f1`, 2026-10-17; `0a32bb8`, 2026-11-17 | Running hosts were not surveyed | **Retain** the runbooks, decisions and concepts as reference; nothing is revived |

### EE-22g and EE-22i members

The rows do not list their members. These are the repositories found that fit.

| Repository | Finding | Recommendation |
| --- | --- | --- |
| `box` | No service, contract or package change since the first scaffold (`617420b`, 2026-03-29) | **Retain** the party → catalog → order design and its 14 open items; if a consumer appears, prove that slice first |
| `homelab-gitops-template` | Validation passed at `8ced46a`, 2026-09-17; no reproducible use recorded | **Maintain**; prove one clean-copy bootstrap |
| `datacluster-template` | `d6ee580`, 2026-09-17. Its status page calls a cluster "Operational" at versions older than its README's | **Integrate** into the Datacluster owner plan; correct or remove that status page |
| `cluster-rebootstrap` | `7345af4`, 2026-09-17; the appservice recovery work references it as of 2026-12-21 | **Integrate** through AS-K02 |
| `sprintctl-bootstrap-template`, `sprintctl-orchestrator` | Archived on GitHub; register: `retired` | **Retain** archived; bootstrap and orchestration patterns |
| `q-spec` | Empty remote. An unversioned local copy holds four tool specifications; three are marked superseded (2026-12-06), the kctl one is not | **Retain** all four, including the kctl one; two bundles from 2026-08-20, one of them reviewed, are kept in the workspace artifacts on one host |
| `cluster-alignment-mvp` | `27f4480`, 2026-08-20; register: `frozen` until given a Git home or retired. It now has one | **Retain** the mapping as reference |
| `vuoro-takeover-experiment` | Empty remote; register: `frozen`, verdict reached | **Retain** the verdict; the empty remote does no harm |

## Successor requirements

These carry requirements that had no owner plan or tracker item. Until the
owner opens one, this section and the original EE row are the plan of record.

- **S1, CV Studio.** All of EE-22b. In order: repair CI; release main, because
  v0.11.3 (2026-08-30) predates nine UX fixes, including one that stops silent
  overwriting of a drafted CV; reconcile the "local-only" requirement with the
  hosted mode the README now documents; then have a nontechnical person complete
  an edit and export with consent and no CV data recorded here.
- **S2, public guides.** All of EE-22c. Re-verify the Box and GitOps cluster
  pages, last verified 2026-10-12, before the site's 90-day limit on 2027-01-10,
  and Homelab Analytics by 2027-01-15. No separate "Operator's Atlas" exists by
  that name; the site's `/explore` page and `atlas.json` are the nearest match,
  and whether they satisfy the name is the operator's call. The mail policy
  belongs to `mta-sts.kotona.app` (`184bb19`, 2023-11-13), whose policy URL
  answered on 2026-12-22. DNS and policy content were not checked.
- **S3, Counterfactual Ops.** AL-K02 now names it as an experiment-only method
  in one of its two campaigns, using a real Vuoro or household outcome as EE-22e
  requires.
- **S4, flow measurement.** ADR-0001's next step, explicit session, blocker and
  verification events, stays with the retained FlowLab; AO-K02 does not cover it.
  It resumes only if someone wants the answer. The ten-session and
  other pre-registered gates stand. The register's looser wake condition (more
  than two sessions) permits a re-run, not an adopt decision.
- **S5, Rack-parts.** All of EE-22h. Print and assemble one build option, record
  measured fit and load, and revise tolerances only if the measurements call for it.

## Gaps

- ERH-006 has no served tracker item; the Bindery items cover other work. Its
  owner names a Windows host, an owned game copy and spawner provenance as the
  blockers ([assessment][erh7], 2026-08-26).
- EE-22j asks for stale guidance to be removed. `project.toml` no longer places
  the cockpit UI in `apps/web`. `docs/ecosystem.md` still describes the
  cockpit, as history, with retirement notices on its two main sections.
- The dispatcher repository may be deleted only when its consumer inventory is
  empty and the package is uninstalled everywhere. That is unverified.
- Could not check: the two Acceptance Lab tracker items (the repository has no
  tracker identity marker); tracker state for FlowLab and the two cluster
  templates (same reason); running hosts; physical parts. Repositories with no
  matching plan text may still have private notes.

[reg]: https://github.com/bayleafwalker/vuoro/blob/339c756/docs/direction/disposition-register.yaml
[erh]: https://github.com/bayleafwalker/bindery-core/blob/373ee0f/docs/roadmap/post-ra2-hardening.yaml
[erh7]: https://github.com/bayleafwalker/bindery-core/blob/373ee0f/docs/assessments/2026-08-26-erh-007-second-runtime.md
[sc]: https://github.com/bayleafwalker/scribectl/blob/7157388/docs/plans/2026-10-18-kaos-roadmap.md
[bw]: https://github.com/bayleafwalker/browser-workbench/blob/c990df6/DELIVERY.md
[al]: https://github.com/bayleafwalker/acceptance-lab/blob/fddbab2/docs/plans/2026-10-18-kaos-roadmap.md
[fl]: https://github.com/bayleafwalker/flowlab/blob/d18ef63/decisions/ADR-0001-flow-capacity.md
[box]: https://github.com/bayleafwalker/box/blob/f205fe7/docs/architecture/implementation-plan.md
[disp]: https://github.com/bayleafwalker/actionq-dispatch/blob/42649f1/docs/runbook.md
[out]: https://github.com/bayleafwalker/outctl/blob/0a32bb8/docs/DISCOVERY_KILL_2026-08-16.md
