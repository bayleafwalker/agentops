---
name: cred-broker
description: Use when a task needs something done at Forgejo (repositories, issues, pull requests, mirrors, tokens, Actions), Forgejo or GitHub API access, a git push to git.apps.kotona.app over HTTPS, or a protected-branch merge. Let the broker do it, or mint a short-lived credential, instead of looking for a token file. Also covers setting the broker up when it is missing and diagnosing it when it fails.
---

## Goal

Have the broker do it (`credctl forge`), or obtain a scoped, short-lived credential
for exactly one repository and one capability. Do not read a long-lived token from disk.

Token files of `fj` and in `~/.config/forgejo/` can still exist. They are being
retired: do not use them, and do not build on them. If the broker refuses something
that the work needs, say what it refused.

## Inputs

- `KUBECONFIG=/projects/dev/appservice/clusters/.kube/config` (a bare `kubectl`
  hits a local kind cluster).
- `credctl` on PATH, from the system profile
  (`/run/current-system/sw/bin/credctl`, packaged in `gitops-nixos`
  `pkgs/credctl.nix`). If it is absent, the host needs a rebuild. Do not reach
  for `/projects/dev/cred-broker/.venv/bin/credctl` — that copy tracks an
  uncommitted working tree, and using it puts two clients on different code
  against one broker.
- A live host identity in `~/.config/cred-broker/workstation/`.

## Steps

1. Check what you actually have before assuming. The session-start hook prints
   this; otherwise:
   ```bash
   ls ~/.config/cred-broker/workstation/          # client.crt, client.key, session.json, server-ca.crt
   openssl x509 -in ~/.config/cred-broker/workstation/client.crt -noout -enddate
   /projects/dev/agentops/hooks/forge-credential.sh inventory
   ```
   Certificates last 24 hours. For an expired identity, follow **Routine renewal
   is agent work**. If the timer probe fails, set the user-bus variables below
   and retry. If a unit is present but not loaded, run `daemon-reload`. Only a
   verified absent unit needs the runbook's timer installation steps.

2. For anything at Forgejo, look here first. No token reaches you:
   ```bash
   credctl forge --help                                  # every operation, and which need a signature
   credctl forge pr.create forgejo:bayleaf/<repo> --head <branch> --title "..." --body-file body.md
   credctl forge pr.show forgejo:bayleaf/<repo> --number N        # with the CI status of its head
   credctl forge issue.list forgejo:bayleaf/<repo>
   credctl forge repo.create forgejo:bayleaf/<new> --description "..." --wait
   credctl forge actions.runs forgejo:bayleaf/<repo>              # each run has an "id": that is the ID below
   credctl forge actions.jobs forgejo:bayleaf/<repo> --run ID     # each job has an "id" too
   credctl forge actions.log forgejo:bayleaf/<repo> --job ID --output job.log
   ```
   `--explain` at the end says whether it is allowed and changes nothing. Exit code 3
   with `approval-required` prints the `credctl approve` command: signing is the owner's
   act; repeat the request with `--step-up-decision-id` afterwards. Exit code 5 means that
   nobody saw the answer: look before repeating. Merging is `credctl merge`.

   For another program that needs a token, mint for one command. The child gets
   `FJ_TOKEN`; nothing is written to disk:
   ```bash
   credctl exec repo.write --repository forgejo:bayleaf/<repo> -- <command>
   ```
   To evaluate policy without minting anything, `credctl explain` takes the same
   arguments.

3. For git over HTTPS, the workstation's Git configuration has the helper. Elsewhere, **both** settings are required:
   ```bash
   git -c credential.useHttpPath=true \
       -c 'credential.helper=!credctl git-credential --capability repo.write' \
       push https://git.apps.kotona.app/bayleaf/<repo>.git <ref>
   ```

4. After creating or editing a Forgejo Authorized Integration, prove it against
   the forge:
   ```bash
   CRED_BROKER_CANARY_REPOSITORY=bayleaf/<repo> \
     /projects/dev/appservice/docs/scripts/cred-broker-forgejo-canary.sh <capability>
   ```
   Nothing broker-side can detect a mistyped claim rule: `audience_for()`
   resolves correctly either way, and the failure appears only as a 401 at the
   forge. Two of ten integrations created on 2026-08-29 shipped broken exactly
   that way while every broker-side check stayed green.

## Capabilities

`repo.read`, `repo.write`, `pr.merge` on forgejo repositories; `pr.manage` also
on github. Each `credctl forge` operation has a grant of its own. What no binding
grants for that repository is denied — that is policy working, not an outage. Policy lives in
`appservice/clusters/main/kubernetes/apps/cred-broker/app/config.yaml`; a new
grant needs a binding, an `allow_authority_gap` flag for forgejo, and an
Authorized Integration audience.

## Troubleshooting

Each of these reads as something other than what it is.

| Symptom | It is not | It is |
|---|---|---|
| `could not read Username for 'https://git.apps.kotona.app'` | a missing credential | `credential.useHttpPath` unset, so the helper received no repository and returned nothing |
| `broker client unavailable: broker server CA bundle is not readable` | a broken identity | `server-ca.crt` missing; run the renewal, which installs it on every run |
| `required command not found: openssl` | a broker problem | a host package gap; `gitops-nixos` `modules/system/devtools.nix` |
| `identity directory must be a non-symlink directory` | corruption | the directory does not exist; `mkdir -p` then `chmod 700` (the renewal requires 0700 even though commissioning does not check) |
| `repository-access-pending` on a new repository | a refusal | access is set up within minutes; `credctl forge repo.show ... --wait` |
| 401 from Forgejo on a freshly minted token | broker misconfiguration | the integration's claim rules do not match the capability; run the canary |
| `not allowed to merge [reason: Not all required status checks successful]` | a credential failure | branch protection. The credential worked — a credential failure is a 401 |

**Never print a Forgejo error body while holding a brokered token.** Forgejo
echoes the whole bearer token back in its 401 message. Assert on
`%{http_code}`; read `.message` only after confirming it carries no token.

## Setting it up

`appservice/docs/runbooks/cred-broker-host-identity.md`. Renewal is
`docs/scripts/cred-broker-refresh-identity.sh`, safe at any frequency and
idempotent; the one-time ceremony is
`docs/scripts/openbao-commission-host-enrollment.sh`, run it with no argument
first so it probes for the PKI role name rather than guessing.

## Routine renewal is agent work

This applies to agents on the commissioned workstation. Cloud routines must
never receive forge or served credentials; they report the limitation instead.

For an already commissioned workstation identity, run the established refresh
helper yourself when the certificate, API session or server CA needs renewal:

```bash
KUBECONFIG=/projects/dev/appservice/clusters/.kube/config \
  /projects/dev/appservice/docs/scripts/cred-broker-refresh-identity.sh
```

This idempotent helper performs local key rotation when due, sends only a CSR
for signing, and keeps credential values inside the child process and identity
files. Agent execution of this existing renewal path is authorized; do not
hand routine renewal back to the operator. Use the normal network sandbox
escalation, check its state-only result, then retry the scoped broker request.
Never generate a key outside the helper, or read, print, copy or move the
private key or session token yourself. The appservice kubeconfig lets the
existing helper fetch the public broker CA, request the short-lived enrollment
service-account token and create the commissioned workstation session; it
supplies no authority for unrelated cluster changes.

Enable the documented user timer after a successful refresh, and verify both
its next run and the service result. Agent shells may lack the desktop bus:

```bash
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
export DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=${XDG_RUNTIME_DIR}/bus}"
# After checking the documented unit links:
systemctl --user daemon-reload
systemctl --user enable --now cred-broker-identity.timer
systemctl --user show cred-broker-identity.timer \
  -p LoadState -p ActiveState -p UnitFileState -p NextElapseUSecRealtime
systemctl --user show cred-broker-identity.service -p Result -p ExecMainStatus
```

A failed connection to the user manager means **could not check**, not that
the timer is absent. Follow the runbook to register the existing units; do not
replace a different managed unit blindly. `credctl session --force` is a
separate host-policy flow and does not replace this workstation helper.

One-time commissioning remains an operator ceremony. Custody of the private
key remains on the host: OpenBao signs a CSR, it does not issue a key. If a
new enrollment ceremony is required, give the operator the runbook commands.
Escalate a renewal failure only after running and diagnosing the helper; report
the exact failed command and state-only error rather than requesting a refresh
that the agent has not tried.

If commissioning is missing or renewal remains broken after diagnosis, say so
and offer the runbook — not to fall back to hunting for a static token. The
static-token path in `vuoro-cloud/scripts/ff-merge-pr.sh` is deliberately loud
and gated behind `FF_MERGE_ALLOW_STATIC_TOKEN`, and the file it wants does not
exist on the workstation.
