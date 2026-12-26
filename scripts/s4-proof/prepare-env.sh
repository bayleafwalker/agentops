#!/usr/bin/env bash
# Build the isolated environment that s4-offline-causal-pg.sh needs: the released
# wheels pinned in artifact-pins.json, checked by digest, and their public
# dependencies. Usage: prepare-env.sh NEW_DIRECTORY   (needs network, uv, python3)
set -euo pipefail
target="${1:?usage: prepare-env.sh NEW_DIRECTORY}"
pins="$(cd -- "$(dirname -- "$0")" && pwd)/artifact-pins.json"
mkdir "$target"
target="$(cd -- "$target" && pwd)"
mkdir "$target/wheels"
uv venv -q -p 3.12 "$target/venv"

python3 - "$pins" "$target" <<'PY'
import hashlib, json, pathlib, re, sys, urllib.request, zipfile

pins, target = json.load(open(sys.argv[1])), pathlib.Path(sys.argv[2])
needed = set()
for name, pin in pins["wheels"].items():
    repository, tag = pin["release"].split("@")
    url = f"https://github.com/{repository}/releases/download/{tag}/{pin['wheel']}"
    with urllib.request.urlopen(url, timeout=60) as response:
        content = response.read()
    if hashlib.sha256(content).hexdigest() != pin["sha256"]:
        sys.exit(f"{pin['wheel']}: digest differs from the pin")
    wheel = target / "wheels" / pin["wheel"]
    wheel.write_bytes(content)
    with zipfile.ZipFile(wheel) as archive:
        metadata = next(n for n in archive.namelist() if n.endswith(".dist-info/METADATA"))
        for line in archive.read(metadata).decode().splitlines():
            if not line.startswith("Requires-Dist: "):
                continue
            requirement, _, marker = line[15:].partition(";")
            # The pinned wheels replace each other's own version choices.
            if " @ " in requirement or re.match(r"[A-Za-z0-9-]+", requirement)[0] in pins["wheels"]:
                continue
            if "extra" not in marker or re.search(r"remote|served|postgres", marker):
                needed.add(requirement.strip())
(target / "requirements.txt").write_text("\n".join(sorted(needed)) + "\n")
PY

uv pip install -q -p "$target/venv/bin/python" -r "$target/requirements.txt"
uv pip install -q -p "$target/venv/bin/python" --no-deps "$target"/wheels/*.whl
echo "$target/venv/bin/python"
