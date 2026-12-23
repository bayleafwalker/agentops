# Delivery baseline, 1 October to 22 December 2026

Retrospective baseline for AO-K02 (agentops#2667), counted on 23 December 2026.
It describes activity. It does not show that the work was correct, used or
improving, and later figures that differ from it are not by themselves evidence
of benefit.

## Pull requests and CI

Pull requests created in the window, from GitHub search. CI counts are
pull-request workflow runs created in the window that ended in success or
failure; cancelled runs are left out. Percentiles use the nearest-rank method.

| Repository | Opened | Merged | Median hours to merge | 90th percentile | CI passed | CI failed |
|---|---|---|---|---|---|---|
| agentops | 283 | 278 | 0.1 | 2.9 | 411 | 32 |
| vuoro | 209 | 209 | 0.2 | 1.2 | 391 | 65 |
| sprintctl | 135 | 134 | 0.1 | 0.4 | 156 | 28 |
| homelab-analytics | 72 | 72 | 0.3 | 1.0 | 81 | 18 |
| scribectl | 13 | 13 | 0.1 | 1.2 | 18 | 0 |
| appservice | 513 | 487 | 0.1 | 9.7 | 1,032 | 316 |
| **Total** | **1,225** | **1,193** | | | **2,089** | **459** |

18% of these runs failed (459 of 2,548). Appservice's merge times cover the 474
merged pull requests in a 500-row export; the other columns are complete.

## Tracker items

Items created in the window, by their state when counted.

| Repository | Created | Accepted | Withdrawn | Not done |
|---|---|---|---|---|
| agentops | 119 | 47 | 2 | 70 |
| homelab-analytics | 55 | 47 | 1 | 7 |
| sprintctl | 50 | 45 | 1 | 4 |
| appservice | 23 | 7 | 0 | 16 |
| vuoro-cloud | 17 | 5 | 1 | 11 |
| vuoro | 16 | 4 | 0 | 12 |
| scribectl | 9 | 7 | 0 | 2 |
| datacluster | 3 | 1 | 0 | 2 |
| cred-broker | 2 | 0 | 0 | 2 |
| kctl | 0 | 0 | 0 | 0 |
| **Total** | **294** | **163** | **5** | **126** |

## Limits

- Pull requests, CI runs and tracker items are separate populations. They were
  not joined, and dividing one by another means nothing.
- Only the repositories listed were counted. Others had pull requests in the
  window, such as sovite and kotona.app on GitHub and Vuoro Cloud and cred-broker
  on Forgejo. The tracker table likewise covers only the ten listed.
- A failed run can be a flaky or timed-out job, and reruns were not separated.
- Time to merge runs from opening the pull request, not from starting the work.
- The tracker export has no finish time, so no item duration is given.
- Unknown: operator, review, maintenance and re-explanation time; rework and
  failed attempts; defects found after acceptance; cost; use by a named consumer.
  Unknown is not zero.
