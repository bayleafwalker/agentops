#!/usr/bin/env bash
# Run owner-lifecycle-probe.py against a throwaway owner service.
#
#   run-owner-probe.sh VUORO_CHECKOUT SERVICE_IMAGE OPENCODE_BINARY ADAPTER_PYTHON SPRINTCTL_BIN > result.json
#
# SERVICE_IMAGE is an immutable vuoro-service reference that is already pulled.
# OPENCODE_BINARY and ADAPTER_PYTHON are /nix/store paths; ADAPTER_PYTHON needs
# the vuoro-client release that the deployed adapter uses. SPRINTCTL_BIN is the
# bin directory of the sprintctl that the session may call. The control runs
# CONTROL=lose-session, CONTROL=allow-all and CONTROL=plain-shell must fail.
#
# PostgreSQL, the owner, OpenCode, the adapter and a fake model provider share an
# internal Docker network without a route out; only the Docker host is reachable.
# As on devbox, OpenCode and the adapter run as different users. Passwords, tokens
# and the TLS key are generated per run and removed with the containers and volumes.
set -euo pipefail
[ $# -eq 5 ] || { sed -n '2,10p' "$0" >&2; exit 2; }
vuoro=$1 image=$2 opencode=$3 python=$4 sprintctl=$5
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
repo=$(git -C "$here" rev-parse --show-toplevel)
umask 077
work=$(mktemp -d)
export COMPOSE_PROJECT_NAME="opencode-owner-probe-$$"
compose() { docker compose -f "$work/deploy/compose/compose.yaml" -f "$work/override.yaml" "$@"; }
cleanup() { compose down --volumes --timeout 5 >&2 || true; rm -rf "$work"; }
trap cleanup EXIT  # before any secret is written

git -C "$vuoro" archive origin/main deploy/compose | tar -x -C "$work"
chmod -R go+rX "$work/deploy"
printf 'networks: {default: {internal: true}}\nservices: {vuoro-service: {ports: !reset []}}\n' > "$work/override.yaml"
for role in ADMIN WORK_MIGRATION WORK_RUNTIME AUDIT_MIGRATION AUDIT_RUNTIME KNOWLEDGE_MIGRATION KNOWLEDGE_RUNTIME; do
  export "VUORO_COMPOSE_${role}_PASSWORD=$(openssl rand -hex 32)"
done
ADAPTER_TOKEN=$(openssl rand -hex 32) SENDER_TOKEN=$(openssl rand -hex 32)
export ADAPTER_TOKEN SENDER_TOKEN VUORO_COMPOSE_IMAGE=$image VUORO_COMPOSE_IDENTITIES_FILE=$work/identities.json
python3 - "$work/identities.json" <<'P'
import json, os, sys
identity = lambda name: {
    "actor": name, "principal_id": f"vuoro-static:{name}:0", "workspace_id": "vuoro-compose", "environment": "vuoro-compose",
    "authorities": ["work:read", "work:evidence"], "repo_ids": ["local-evaluation"]}
json.dump({"schema_version": "vuoro-identities/v1", "identities": {
    os.environ["ADAPTER_TOKEN"]: identity("adapter"), os.environ["SENDER_TOKEN"]: identity("sender")}}, open(sys.argv[1], "w"))
P
chmod 644 "$work/identities.json"  # read by the container's uid; the parent directory is private
mkdir "$work/run"
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 2 -subj /CN=127.0.0.1 \
  -addext subjectAltName=IP:127.0.0.1 -keyout "$work/run/tls.key" -out "$work/run/tls.crt" 2>/dev/null
printf '#!/bin/sh\nexec %s -I %s "$@"\n' "$python" "$repo/scripts/successor_shell.py" > "$work/run/successor-shell"
chmod 755 "$work/run" "$work/run/successor-shell" && chmod 644 "$work/run/tls.crt"  # the session user reads the certificate

compose up -d --wait --pull never postgres >&2
compose run --pull never --rm migrate >/dev/null
compose up -d --no-build --pull never vuoro-service >&2
docker run --rm --pull never --network "container:$(compose ps -q vuoro-service)" --user 0:0 \
  --cap-drop ALL --cap-add SETUID --cap-add SETGID --security-opt no-new-privileges --read-only --tmpfs /tmp \
  --tmpfs /work:mode=1777 --tmpfs /session:uid=12345,gid=20000,mode=0700 \
  -v /nix/store:/nix/store:ro -v "$repo:$repo:ro" -v "$work/run:/tls:ro" \
  -e PATH="$sprintctl:/usr/bin:/bin" -e ADAPTER_UID="$(id -u)" -e ADAPTER_SCRIPTS="$repo/scripts" -e OPENCODE_BINARY="$opencode" \
  -e SSL_CERT_FILE=/tls/tls.crt -e TLS_KEY=/tls/tls.key -e ADAPTER_TOKEN -e SENDER_TOKEN -e CONTROL="${CONTROL:-}" \
  --entrypoint "$python" postgres:16 "$here/owner-lifecycle-probe.py"
