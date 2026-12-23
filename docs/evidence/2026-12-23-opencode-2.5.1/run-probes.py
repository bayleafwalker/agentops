#!/usr/bin/env python3
"""Rerun the retained OpenCode v2 probes against one installed binary.

    run-probes.py BINARY VERSION OUTDIR [--ssh devbox-agent]

Each probe runs in its own `bwrap --unshare-net` sandbox with a cleared
environment, temporary state, synthetic credentials and a loopback fake
provider. The probes assert their own expectations; differences from the
2.0.32 results are listed for review. Exit status 1 means a probe failed.
"""

import argparse
import base64
import concurrent.futures
import gzip
import hashlib
import json
import pathlib
import re
import shlex
import subprocess
import sys

HERE = pathlib.Path(__file__).resolve().parent
BASE = HERE.parent / "2026-11-03-opencode-v2"
CLIENT = HERE.parents[2] / "scripts/opencode_v2.py"
OLD_BINARY = re.compile(r"/nix/store/[a-z0-9]+-opencode-2\.0\.32/bin/opencode")
# probe -> retained 2.0.32 result with the same shape, if there is one
PROBES = {
    "info-session-list-probe.py": None,
    "denyall-tools-probe.py": None,
    "opencode-v2-mcp-discovery-probe-2026-11-03.py": "opencode-v2-mcp-discovery-result-2026-11-03.json",
    "opencode-v2-message-shapes-probe.py": "opencode-v2-message-shapes-result-2026-11-03.json",
    "opencode-v2-policy-qualification-probe.py": "opencode-v2-policy-qualification-result-2026-11-03.json",
    "opencode-v2-prompt-admission-probe.py": "opencode-v2-prompt-admission-result-2026-11-03.json",
    "opencode-v2-shell-metachar-probe.py": "opencode-v2-shell-metachar-result-2026-11-03.json",
    "opencode-v2-tool-policy-probe-2026-11-03.py": "opencode-v2-tool-policy-result-2026-11-03.json",
    "session-transport-probe.py": "session-transport-result.json",
    "wire-admission-probe.py": "wire-admission-result.json",
    "terminal-observer-probe.py": None,
}


def source(name, binary, version, client_sha):
    path = HERE / name if (HERE / name).exists() else BASE / name
    text = OLD_BINARY.sub(binary, path.read_text()).replace("2.0.32", version)
    text = re.sub(r'^MODULE_SHA256 = .*$', f'MODULE_SHA256 = "{client_sha}"', text, flags=re.M)
    if name == "denyall-tools-probe.py":
        # Its 4096-token fake model makes newer releases compact instead of offering tools.
        text = text.replace('"context": 4096', '"context": 128000')
    return text


def pack(data):
    return base64.b64encode(gzip.compress(data)).decode()


def run(name, args, client):
    text = source(name, args.binary, args.version, hashlib.sha256(client).hexdigest())
    inner = (f"echo {pack(client)} | base64 -d | gunzip > /tmp/opencode_v2.py; "
             "cp /tmp/opencode_v2.py /tmp/opencode_v2_wire.py; exec python3 -")
    command = (f"echo {pack(text.encode())} | base64 -d | gunzip | timeout 75 bwrap --unshare-net --die-with-parent "
               "--ro-bind / / --tmpfs /tmp --dev /dev --proc /proc --clearenv "
               "--setenv PATH /run/current-system/sw/bin:/usr/bin:/bin "
               f"--setenv OPENCODE_BINARY {shlex.quote(args.binary)} --setenv OPENCODE_VERSION {shlex.quote(args.version)} "
               f"sh -c {shlex.quote(inner)}")
    argv = ["ssh", args.ssh, command] if args.ssh else ["sh", "-c", command]
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=90, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return name, None, "timed out"
    try:
        return name, json.loads(done.stdout) if done.returncode == 0 else None, done.stderr[-400:]
    except ValueError:
        return name, None, "output is not JSON"


def flat(value, path=""):
    if isinstance(value, dict):
        for key, child in value.items():
            yield from flat(child, f"{path}/{key}")
    elif isinstance(value, list):
        yield f"{path}#len", len(value)
        for index, child in enumerate(value):
            yield from flat(child, f"{path}/{index}")
    elif isinstance(value, str):
        yield path, re.sub(r"/nix/store/\S+|(?:ses|msg)_\w+|[0-9a-f]{16,}|\d+\.\d+\.\d+|/tmp/\S+|:\d{4,5}\b|\b\d{10,}\b", "*", value)
    else:
        yield path, "*" if type(value) in (int, float) and value > 1e6 else value


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("binary")
    parser.add_argument("version")
    parser.add_argument("outdir", type=pathlib.Path)
    parser.add_argument("--ssh", help="run the sandboxes on this host")
    parser.add_argument("--client", type=pathlib.Path, default=CLIENT, help="client to test, such as an older one as a control")
    args = parser.parse_args()
    args.outdir.mkdir(parents=True, exist_ok=True)
    client, failed = args.client.read_bytes(), []
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        for name, result, error in pool.map(lambda n: run(n, args, client), PROBES):
            if result is None:
                failed.append(name)
                print(f"FAIL {name}: {error.strip()}")
                continue
            stem = re.sub(r"-probe.*", "", name)
            (args.outdir / f"{stem}.json").write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
            note = "no comparable 2.0.32 result"
            if PROBES[name]:
                old = dict(flat(json.loads((BASE / PROBES[name]).read_text())))
                new = dict(flat(result))
                changed = sorted(k for k in old.keys() | new.keys() if old.get(k, "<absent>") != new.get(k, "<absent>"))
                note = f"{len(changed)} differences from 2.0.32" + "".join(f"\n     {k}" for k in changed[:20])
            print(f"PASS {name}: {note}")
    return bool(failed)


if __name__ == "__main__":
    sys.exit(main())
