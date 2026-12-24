#!/usr/bin/env python3
"""Check the EC-01 estate interface inventory: `agentops estate-interfaces`.

`docs/architecture/estate-interface-inventory.json` records every machine
interface the estate owns, with an owner, evidence and one of the four
dispositions the EC-00 decision set: migrate, adapt, retain, retire. It extends
the October source extracts instead of replacing them: every record in those
files must be claimed by a boundary here.

Without options the check needs nothing but this checkout, so CI runs it. It
refuses:

* a boundary without an owner, a disposition or evidence;
* `retire` while the consumer population is not known, and a retained boundary
  without a rationale;
* `migrate` or `adapt` without a named writer, one-writer rule, rollback, shim
  expiry and an owner item (or the statement that EC-19 must commission one);
* a repository with neither a boundary nor a reason for having none;
* an unclaimed earlier record, a stale count or a stale readable summary;
* a row that is not a public GitHub repository, consumer evidence from anywhere
  else, and any statement about what is installed or running.

The complete inventory, with private repositories and live observations, is kept
outside this repository. `--complete FILE` checks it, and with `--publish` writes
the public document and its summary from it. Publishing asks GitHub, without
credentials, which repositories are public. A repository GitHub does not confirm,
and every repository on another forge, is private: only its count is published. Read
every sentence yourself first: no check can recognise a private fact that names no
repository. `--confirm` asks GitHub about the committed document. If
private detail is left in the result, or GitHub cannot be asked, nothing is written.

With local checkouts these compare the inventory (the complete one when given)
with the estate itself:

* `--discover DIR` finds Git checkouts and refuses one the inventory lacks;
* `--forge-list FILE` does the same for `gh repo list --json name,visibility`,
  and refuses a repository recorded with the wrong visibility;
* `--verify-source DIR` re-reads each evidence file at its pinned revision and
  refuses an entry point, HTTP or MCP server, schema, hook, script, job or
  plugin in the source that no boundary covers. `--current` looks at the fetched
  default branch instead of the pin, to find interfaces added since.

`--write-summary` rewrites the readable summary and the counts.
Source is read from Git objects only. Exit 0 when everything passes, 1 otherwise.
"""
from __future__ import annotations

import argparse
import copy
import fnmatch
import hashlib
import json
import os
import re
import subprocess
import sys
import tomllib
import urllib.request
from collections import Counter
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
INVENTORY = ROOT / "docs" / "architecture" / "estate-interface-inventory.json"
SCHEMA = "agentops-estate-interface-inventory/v1"
DISPOSITIONS = ("migrate", "adapt", "retain", "retire")
POPULATIONS = ("known", "source-search-only", "unknown")
LIVE_STATES = ("observed", "unknown", "recorded-privately", "not-applicable")
UNSET = {"", "unknown", "unassigned", "owner-unconfirmed", "none", "tbd"}
ITEM = re.compile(r"^[a-z0-9][a-z0-9.-]*#\d+$")
COMMISSION = "EC-19 (agentops#2752) must commission"
REVISION = re.compile(r"^[0-9a-f]{40}$")
PRIVATELY = "recorded-privately"
OWNER = "bayleafwalker"
FORGE = f"https://api.github.com/users/{OWNER}/repos?type=owner&per_page=100"
# Words that say what runs or is installed somewhere. The public document has none.
LIVE_WORDS = re.compile(
    r"\b(workstation|devbox|infra|installed|deployed|observed|operator cluster"
    r"|(?<![/-])live|(?<!long-)running|\d+\.\d+\.\d+\.\d+)\b", re.I)
# Private repositories this repository names elsewhere, for the check without the
# complete inventory. Never add a name here that is not published already.
NAMED_PRIVATE = ("vuoro-cloud", "appservice", "gitops-nixos", "datacluster", "local-inference", "frontier-weave")
# Where a name that is already public may stand: as an owner, or in a tracker reference.
OWNER_FIELDS = {"owner", "authority_and_persistence", "members.owner"}

# Every field the plan's "EC-01 records for each boundary" list names. The value
# may be the word "unknown"; the field may not be missing.
FIELDS = (
    "id", "repository", "owner", "name", "source", "live_observation", "producer",
    "consumers", "supported_versions", "contract", "authentication", "protected_target",
    "authority_and_persistence", "data_class", "retention", "delivery", "traffic",
    "required_outcome", "disposition", "rationale", "target_package",
    "generated_projection", "compatibility_window", "implementation_item", "cutover",
    "prior_records",
)
CUTOVER = (
    "authoritative_writer", "one_writer_rule", "reconciliation", "rollback",
    "unsupported_old_clients", "shim_expiry", "removal_evidence", "fault_injection",
)
PRIOR = {
    "docs/architecture/2026-10-18-estate-source-interface-census.json":
        ("interface_candidates", "member_level_source_boundaries"),
    "docs/architecture/2026-10-18-estate-first-consumer-contracts.json": ("records",),
    "docs/architecture/2026-10-18-estate-owner-source-interfaces.json": ("interfaces",),
    "docs/architecture/2026-10-18-estate-owner-source-increment-2.json": ("interfaces",),
}

# --- source signals -------------------------------------------------------------------

SKIPPED_PARTS = frozenset({
    "tests", "test", "testdata", "fixtures", "node_modules", "vendor", "third_party",
    "docs", "_artifacts", "evidence", "examples", "example", "archive", "testing",
    "traces", "assessments", "site-packages",
})
TEST_FILE = re.compile(r"^test_|_test\.go$|\.(test|spec)\.[mc]?[jt]sx?$")
CODE = {".py", ".rs", ".go", ".ts", ".tsx", ".mjs", ".js", ".cs", ".fs"}
SCRIPT = {".sh", ".py", ".mjs", ".js", ".ps1", ""}
HTTP = re.compile(
    rb"FastAPI\(|APIRouter\(|Starlette\(|\bRoute\(|HTTPServer\(|BaseHTTPRequestHandler"
    rb"|axum::|http\.HandleFunc|express\(|createServer\(")
MCP = re.compile(rb"FastMCP\(|McpServer\(|[\"']tools/list[\"']|@mcp\.tool")
KUBE = re.compile(rb"^kind: (CustomResourceDefinition|CronJob)\s*$", re.M)
MANIFESTS = {"pyproject.toml", "package.json", "Cargo.toml"}


def git(root: Path, *args: str, stdin: bytes | None = None) -> bytes:
    run = subprocess.run(["git", "-C", str(root), *args], input=stdin, capture_output=True)
    if run.returncode:
        raise ValueError(f"git {args[0]} failed in {root}: {run.stderr.decode().strip()}")
    return run.stdout


def blobs(root: Path, revision: str, paths: list[str]) -> dict[str, bytes]:
    if not paths:
        return {}
    out = git(root, "cat-file", "--batch",
              stdin="".join(f"{revision}:{path}\n" for path in paths).encode())
    found, at = {}, 0
    for path in paths:
        end = out.index(b"\n", at)
        header = out[at:end].split()
        at = end + 1
        if header[-1] == b"missing":
            continue
        size = int(header[-1])
        found[path] = out[at:at + size]
        at += size + 1
    return found


def _entries(path: str, text: bytes) -> set[str]:
    name = PurePosixPath(path).name
    if name == "package.json":
        data = json.loads(text)
        commands = data.get("bin") or {}
        if isinstance(commands, str):
            commands = {data.get("name", path): commands}
        return {f"entry:{command}" for command in commands}
    data = tomllib.loads(text.decode())
    if name == "Cargo.toml":
        return {f"entry:{target['name']}" for target in data.get("bin", [])}
    project = data.get("project", {})
    found = {f"entry:{command}" for command in project.get("scripts", {})}
    for group, points in project.get("entry-points", {}).items():
        found |= {f"entry:{group}:{point}" for point in points}
    return found


def signals(root: Path, revision: str) -> set[str]:
    """Machine interfaces the source declares: `entry:NAME` or a path."""
    listed = git(root, "ls-tree", "-r", "-z", "--name-only", revision).decode().split("\0")
    paths = [p for p in listed if p and not TEST_FILE.search(PurePosixPath(p).name)
             and not SKIPPED_PARTS & set(PurePosixPath(p).parts[:-1])]
    wanted = [p for p in paths if PurePosixPath(p).name in MANIFESTS
              or PurePosixPath(p).suffix in CODE | {".yaml", ".yml"}]
    text = blobs(root, revision, wanted)
    found: set[str] = set()
    for path in paths:
        pure = PurePosixPath(path)
        name, parts, body = pure.name, pure.parts, text.get(path, b"")
        if name in MANIFESTS:
            try:
                found |= _entries(path, body)
            except (ValueError, UnicodeDecodeError) as exc:
                raise ValueError(f"{root.name}: cannot read {path}: {exc}") from exc
        elif (pure.suffix in {".proto", ".tsp"} or name in {"plugin.json", "marketplace.json", "SKILL.md"}
              or name.endswith((".schema.json", ".dispatch.json", ".mcp.json"))):
            found.add(path)
        elif len(parts) > 2 and parts[0] in {".github", ".forgejo", ".gitea"} and parts[1] == "workflows":
            found.add(path)
        elif name == "main.go" and "cmd" in parts:
            found.add(f"entry:{parts[-2]}")
        elif "hooks" in parts[:-1] and pure.suffix in SCRIPT:
            found.add(path)
        elif len(parts) > 1 and parts[0] in {"scripts", "bin", "tools", "ops"} and pure.suffix in SCRIPT:
            found.add(path)
        elif pure.suffix in CODE and (HTTP.search(body) or MCP.search(body)):
            found.add(path)
        elif pure.suffix in {".yaml", ".yml"} and KUBE.search(body):
            found.add(path)
    return found


# --- the document ---------------------------------------------------------------------

def unset(value: object) -> bool:
    return not value or (isinstance(value, str) and value.strip().lower() in UNSET)


def owner_task(value: object) -> bool:
    return isinstance(value, str) and (bool(ITEM.match(value)) or value.startswith(COMMISSION))


def _boundary(entry: dict, repos: dict[str, dict], observations: dict, root: Path) -> list[str]:
    label = entry.get("id") or f"boundary without id ({entry.get('name', '?')})"
    bad = [f"{label}: missing field {field}" for field in FIELDS if field not in entry]
    if unset(entry.get("owner")):
        bad.append(f"{label}: no owner")
    disposition = entry.get("disposition")
    if disposition not in DISPOSITIONS:
        bad.append(f"{label}: no disposition (one of {', '.join(DISPOSITIONS)})")
    if unset(entry.get("rationale")):
        bad.append(f"{label}: no rationale for its disposition")

    repo = repos.get(entry.get("repository", ""))
    if repo is None:
        bad.append(f"{label}: repository {entry.get('repository')!r} is not in the inventory")
    source = entry.get("source") or {}
    evidence = source.get("evidence") or []
    if not evidence:
        bad.append(f"{label}: no evidence")
    for item in evidence:
        if "document" in item:
            path = root / item["document"]
            if not path.is_file():
                bad.append(f"{label}: evidence document {item['document']} does not exist")
        elif not item.get("path") or not re.fullmatch(r"[0-9a-f]{64}", item.get("sha256", "")):
            bad.append(f"{label}: evidence needs a document, or a path and its SHA-256")
    if repo and source.get("revision") != repo.get("revision"):
        bad.append(f"{label}: source revision differs from its repository's")

    live = entry.get("live_observation") or {}
    if live.get("state") not in LIVE_STATES:
        bad.append(f"{label}: live observation needs a state ({', '.join(LIVE_STATES)})")
    elif live["state"] == "observed":
        refs = live.get("observations") or []
        if not refs or any(ref not in observations for ref in refs):
            bad.append(f"{label}: an observed state must cite a recorded observation")

    consumers = entry.get("consumers") or {}
    population = consumers.get("population")
    if population not in POPULATIONS:
        bad.append(f"{label}: consumer population must be one of {', '.join(POPULATIONS)}")
    if population != "unknown" and unset(consumers.get("basis")):
        bad.append(f"{label}: a {population} consumer population needs its basis")
    if disposition == "retire" and population != "known":
        bad.append(f"{label}: retire refused, its consumers are not known")
    known = consumers.get("known") or []
    for consumer in known:
        if unset(consumer.get("name")) or unset(consumer.get("evidence")):
            bad.append(f"{label}: a consumer needs a name and evidence")
        if disposition != "retain" and not owner_task(consumer.get("migration_owner")):
            bad.append(f"{label}: consumer {consumer.get('name')} has no migration owner item "
                       f"and does not say '{COMMISSION}'")

    if disposition in ("migrate", "adapt", "retire"):
        if not owner_task(entry.get("implementation_item")):
            bad.append(f"{label}: no implementation item, and it does not say '{COMMISSION}'")
        cutover = entry.get("cutover") or {}
        bad += [f"{label}: cutover has no {field}" for field in CUTOVER if unset(cutover.get(field))]
    blocked = entry.get("retirement_candidate")
    if blocked is not None and unset(blocked.get("blocked_by")):
        bad.append(f"{label}: a retirement candidate must say what blocks it")
    return bad


def names(repo: dict) -> set[str]:
    return {repo["name"], *repo.get("aliases", [])}


# Every key the public document may hold. Anything else is refused, not copied.
KEYS = {
    "": {"schema", "captured_at", "item", "statement", "migration_rule", "gaps", "withheld", "counts",
         "repositories", "boundaries"},
    "withheld": {"repositories", "boundaries", "consumer_groups", "prior_records"},
    "repositories": {"name", "owner", "visibility", "forge", "forge_name", "aliases", "revision",
                     "no_revision_reason", "no_interface_reason", "not_interfaces"},
    "repositories.not_interfaces": {"signal", "reason"},
    "boundaries": {*FIELDS, "members", "retirement_candidate"},
    "boundaries.source": {"revision", "evidence", "covers", "member_covers"},
    "boundaries.source.evidence": {"path", "sha256", "document"},
    "boundaries.live_observation": {"state"},
    "boundaries.consumers": {"population", "basis", "known"},
    "boundaries.consumers.known": {"name", "kind", "evidence", "version", "migration_owner"},
    "boundaries.members": {"repository", "owner", "covers", "count"},
    "boundaries.cutover": set(CUTOVER),
    "boundaries.retirement_candidate": {"wanted_by", "blocked_by"},
}


def unlisted(value: object, path: str = ""):
    """Keys the public document has no place for. `counts` is compared with the computed one."""
    if isinstance(value, list):
        for item in value:
            yield from unlisted(item, path)
    elif isinstance(value, dict) and path != "counts":
        for key, item in value.items():
            if key not in KEYS.get(path, set()):
                yield f"{path or 'document'}: unlisted key {key}"
            else:
                yield from unlisted(item, f"{path}.{key}" if path else key)


def mentions(document: dict, name: str, public_name: bool, shared: bool = False):
    """Places that name a private repository.

    An unpublished name may appear nowhere. A name this repository already
    publishes may be an owner or a tracker reference, never a path into the
    repository. `shared`: a public repository has the same name.
    """
    whole = re.compile(rf"(?<![\w-]){re.escape(name)}(?![\w-])", re.I)
    inside = re.compile(rf"(?<![\w-]){re.escape(name)}(?=[:/])", re.I)
    for part in ("item", "captured_at", "statement", "migration_rule", "gaps", "repositories", "boundaries"):
        for path, text in strings(document.get(part), part):
            field = path.removeprefix("boundaries.").removeprefix("repositories.")
            if field == "prior_records":
                continue  # ids of the public October records, compared with those files
            # A path in a listed public repository is public whatever it is called.
            own_path = field in {"source.evidence.path", "source.covers", "members.covers", "source.member_covers"}
            if not public_name:
                found = whole.search(text)
            elif own_path:
                found = None
            elif inside.search(text):
                found = True
            else:
                found = not shared and field not in OWNER_FIELDS and whole.search(re.sub(r"[\w-]+#\d+", "", text))
            if found:
                yield f"{path}: names or quotes private repository {name}"


def twins(repos: list[dict]) -> list[str]:
    seen: dict[tuple, str] = {}
    bad = []
    for repo in repos:
        if repo.get("forge") in (None, "none"):
            continue
        key = (repo["forge"], str(forge_name(repo)).lower())
        if key in seen:
            bad.append(f"{repo.get('name')}: same forge repository as {seen[key]}")
        seen.setdefault(key, repo.get("name"))
    return bad


def published(name: str, repo: dict, root: Path = ROOT) -> bool:
    """True when the document in `published_in` already names it in this repository."""
    path = root / (repo.get("published_in") or "missing")
    return path.is_file() and bool(re.search(
        rf"(?<![\w-]){re.escape(name)}(?![\w-])", path.read_text(errors="replace")))


def forge_name(repo: dict) -> str:
    return repo.get("forge_name", repo["name"])


def strings(value: object, path: str = ""):
    if isinstance(value, dict):
        for key, item in value.items():
            yield from strings(item, f"{path}.{key}" if path else key)
    elif isinstance(value, list):
        for item in value:
            yield from strings(item, path)
    elif isinstance(value, str):
        yield path, value


def sourced(consumer: dict, public: set[str]) -> bool:
    """True when every piece of evidence is a path in a public repository."""
    return consumer.get("kind") == "source" and all(
        re.match(r"^[\w.-]+:\S+$", part) and part.split(":")[0] in public
        for part in str(consumer.get("evidence")).split("; "))


def public_only(data: dict) -> list[str]:
    """What the public document may not say, as far as it can be judged offline."""
    bad = list(unlisted(data))
    public = {repo.get("name") for repo in data.get("repositories", [])}
    for repo in data.get("repositories", []):
        if repo.get("visibility") != "public" or repo.get("forge") != "github":
            bad.append(f"{repo.get('name')}: only public GitHub repositories may be listed")
    if data.get("observations"):
        bad.append("live observations belong in the complete inventory")
    withheld = data.get("withheld", {})
    if any(not isinstance(withheld.get(kind), int)
           for kind in ("repositories", "boundaries", "consumer_groups", "prior_records")):
        bad.append("the document must count what it withholds")
    for entry in data.get("boundaries", []):
        if entry.get("live_observation") != {"state": PRIVATELY}:
            bad.append(f"{entry.get('id')}: live observations belong in the complete inventory")
        for consumer in (entry.get("consumers") or {}).get("known") or []:
            if not sourced(consumer, public):
                bad.append(f"{entry.get('id')}: consumer evidence must be a path in a listed repository")
    for part, value in data.items():
        for path, text in strings(value, part):
            if LIVE_WORDS.search(text):
                bad.append(f"{path}: describes what runs or is installed somewhere: {text[:60]}")
    for part in ("repositories", "boundaries"):
        for path, text in strings(data.get(part), part):
            if path.endswith(".owner") and not re.fullmatch(r"[\w.-]+", text):
                bad.append(f"{path}: an owner must be a bare name")
    for name in NAMED_PRIVATE:
        bad += mentions(data, name, public_name=True)
    return bad


def check(data: dict, root: Path = ROOT, complete: bool = False) -> list[str]:
    if data.get("schema") != SCHEMA:
        return [f"inventory: schema must be {SCHEMA}"]
    bad: list[str] = [] if complete else public_only(data)
    entries = data.get("boundaries", [])
    repos = {repo.get("name"): repo for repo in data.get("repositories", [])}
    if len(repos) != len(data.get("repositories", [])):
        bad.append("a repository is listed twice")
    bad += twins(data.get("repositories", []))
    for name, count in Counter(entry.get("id") for entry in entries).items():
        if count > 1:
            bad.append(f"{name}: listed {count} times")
    holders = {entry.get("repository") for entry in entries}
    holders |= {member["repository"] for entry in entries for member in entry.get("members", [])}
    for name, repo in repos.items():
        if unset(repo.get("owner")):
            bad.append(f"{name}: repository has no owner")
        if repo.get("visibility") not in ("public", "private"):
            bad.append(f"{name}: visibility must be public or private")
        if repo.get("published_in") and not published(name, repo, root):
            bad.append(f"{name}: published_in does not name it")
        if name not in holders and unset(repo.get("no_interface_reason")):
            bad.append(f"{name}: no boundary, and no reason for having none")
        if not REVISION.match(repo.get("revision") or "") and unset(repo.get("no_revision_reason")):
            bad.append(f"{name}: needs a full source revision, or a reason for having none")
    for entry in entries:
        bad += _boundary(entry, repos, data.get("observations", {}), root)
        for member in entry.get("members", []):
            if member.get("repository") not in repos or unset(member.get("owner")):
                bad.append(f"{entry.get('id')}: member {member.get('repository')} needs a listed "
                           "repository and an owner")

    earlier: set[str] = set()
    for path, groups in PRIOR.items():
        document = json.loads((root / path).read_text())
        earlier |= {record["id"] for group in groups for record in document[group]}
    claimed = {record for entry in entries for record in entry.get("prior_records", [])}
    if len(earlier - claimed) != data.get("withheld", {}).get("prior_records", 0):
        bad += [f"{record}: earlier EC-01 record not claimed by any boundary"
                for record in sorted(earlier - claimed)]
    bad += [f"{record}: claimed, but no earlier EC-01 record has this id" for record in sorted(claimed - earlier)]
    if not complete and data.get("counts") != counts(data):
        bad.append("counts are stale: run with --write-summary")
    return bad


def counts(data: dict) -> dict:
    entries = data.get("boundaries", [])
    return {
        "repositories_listed": len(data.get("repositories", [])),
        "boundaries": len(entries),
        "family_members": sum(len(e.get("members", [])) for e in entries),
        "dispositions": {d: sum(e.get("disposition") == d for e in entries) for d in DISPOSITIONS},
        "consumer_population": {p: sum((e.get("consumers") or {}).get("population") == p for e in entries)
                                for p in POPULATIONS},
        "retirement_candidates_blocked": sum("retirement_candidate" in e for e in entries),
        "implementation_to_commission": sum(
            str(e.get("implementation_item")).startswith(COMMISSION) for e in entries),
        "consumer_groups_to_commission": sum(
            str(c.get("migration_owner")).startswith(COMMISSION)
            for e in entries for c in (e.get("consumers") or {}).get("known", [])),
    }


# --- publishing -------------------------------------------------------------------------

def forge_public() -> set[str]:
    """Names of OWNER's repositories that GitHub shows to a caller without credentials."""
    found: set[str] = set()
    for page in range(1, 11):
        request = urllib.request.Request(f"{FORGE}&page={page}", headers={"User-Agent": "estate-interfaces"})
        with urllib.request.urlopen(request, timeout=30) as reply:
            listed = json.load(reply)
        found |= {repo["name"] for repo in listed if repo.get("visibility") == "public"}
        if len(listed) < 100:
            break
    else:
        raise ValueError("the forge lists more repositories than this reads")
    if not found:
        raise ValueError("the forge confirmed no public repository")
    return found


def confirmed(repo: dict, forge: set[str]) -> bool:
    return repo.get("visibility") == "public" and repo.get("forge") == "github" and forge_name(repo) in forge


def publish(complete: dict, forge: set[str]) -> dict:
    """The public document: only what the confirmed public repositories' own source shows."""
    rows = [copy.deepcopy(repo) for repo in complete["repositories"] if confirmed(repo, forge)]
    public = {repo["name"] for repo in rows}
    hidden = [entry for entry in complete["boundaries"] if entry["repository"] not in public]
    entries, dropped = [], 0
    for entry in complete["boundaries"]:
        if entry["repository"] not in public:
            continue
        entry = copy.deepcopy(entry)
        for name, value in entry.pop("public", {}).items():
            entry[name] = {**entry[name], **value} if isinstance(value, dict) else value
        entry["live_observation"] = {"state": PRIVATELY}
        entry["traffic"] = "Not measured."
        known = entry["consumers"].get("known") or []
        kept = [consumer for consumer in known if sourced(consumer, public)]
        dropped += len(known) - len(kept)
        entry["consumers"]["known"] = kept
        if "members" in entry:
            entry["members"] = [m for m in entry["members"] if m["repository"] in public]
        entries.append(entry)
    document = {key: copy.deepcopy(complete[key]) for key in
                ("schema", "captured_at", "item", "statement", "migration_rule", "gaps")}
    document["withheld"] = {
        "repositories": len(complete["repositories"]) - len(rows),
        "boundaries": len(hidden),
        "consumer_groups": dropped,
        "prior_records": len({record for entry in hidden for record in entry.get("prior_records", [])}),
    }
    document.update(repositories=rows, boundaries=entries)
    document["counts"] = counts(document)
    return document


def guard(document: dict, complete: dict, forge: set[str]) -> list[str]:
    """Judge a public document on its own, whatever produced it."""
    bad = public_only(document)
    rows = {repo["name"]: repo for repo in document["repositories"]}
    bad += [f"{name}: the forge does not confirm it is public"
            for name, repo in rows.items() if not confirmed(repo, forge)]
    allowed = {name for name, repo in rows.items() if confirmed(repo, forge)}
    for entry in document["boundaries"]:
        for name in [entry["repository"], *(m["repository"] for m in entry.get("members", []))]:
            if name not in allowed:
                bad.append(f"{entry['id']}: {name} is not a confirmed public repository")
    shared = {forge_name(repo).lower() for repo in rows.values()}
    for repo in complete["repositories"]:
        if not confirmed(repo, forge):
            for name in sorted(names(repo) | {forge_name(repo)}):
                bad += mentions(document, name, published(name, repo), name.lower() in shared)
    return bad


# --- comparison with the estate -------------------------------------------------------

def discover(base: Path, derived: list[str]) -> dict[str, tuple[str, str]]:
    """Git repositories below base: common directory -> (directory name, origin name)."""
    found: dict[str, tuple[str, str]] = {}
    for current, dirs, files in os.walk(base):
        here = Path(current)
        relative = here.relative_to(base).as_posix()
        if here != base and (here / ".git").exists():
            run = subprocess.run(["git", "-C", str(here), "rev-parse", "--path-format=absolute",
                                  "--git-common-dir"], capture_output=True, text=True)
            if run.returncode == 0:
                common = Path(run.stdout.strip())
                main = common.parent if common.name == ".git" else common
                origin = subprocess.run(["git", "-C", str(here), "config", "remote.origin.url"],
                                        capture_output=True, text=True).stdout.strip()
                found[str(common)] = (main.name, origin.rstrip("/").split("/")[-1].removesuffix(".git"))
            dirs[:] = []
            continue
        depth = 0 if here == base else len(here.relative_to(base).parts)
        dirs[:] = [d for d in dirs if depth < 3 and d != "node_modules" and not d.endswith(".worktrees")
                   and not any(fnmatch.fnmatch((f"{relative}/{d}" if depth else d), p) for p in derived)]
    return found


def compare(data: dict, args: argparse.Namespace) -> tuple[list[str], list[str]]:
    bad, notes = [], []
    repos = data["repositories"]
    known = set().union(*(names(repo) | {forge_name(repo)} for repo in repos))
    hint = "" if not data.get("withheld") else " (or it is private: pass --complete)"
    if args.discover:
        found = discover(args.discover, list(data.get("derived_checkouts", {})))
        for directory, origin in sorted(found.values()):
            if directory not in known and origin not in known:
                bad.append(f"discovered repository {directory} is missing from the inventory{hint}")
        notes.append(f"{len(found)} repositories discovered below {args.discover}")
    if args.forge_list:
        recorded = {name: repo["visibility"] for repo in repos if repo.get("forge", "github") == "github"
                    for name in names(repo) | {forge_name(repo)}}
        listed = json.loads(args.forge_list.read_text())
        for repo in listed:
            if repo["name"] not in known:
                bad.append(f"forge repository {repo['name']} is missing from the inventory{hint}")
            elif recorded.get(repo["name"], repo["visibility"].lower()) != repo["visibility"].lower():
                bad.append(f"{repo['name']}: recorded as {recorded[repo['name']]}, "
                           f"the forge says {repo['visibility'].lower()}")
        notes.append(f"{len(listed)} forge repositories compared")
    if args.verify_source:
        read = 0
        for repo in repos:
            if not REVISION.match(repo.get("revision") or ""):
                continue
            path = args.verify_source / repo.get("checkout", repo["name"])
            if not (path / ".git").exists():
                notes.append(f"{repo['name']}: source not verified, no checkout")
                continue
            bad += verify(data, repo, path, args.current)
            read += 1
        notes.append(f"{read} repositories verified against source")
    return bad, notes


def default_branch(path: Path) -> str:
    for ref in ("origin/HEAD", "origin/main", "origin/master", "HEAD"):
        if subprocess.run(["git", "-C", str(path), "rev-parse", "-q", "--verify", ref],
                          capture_output=True).returncode == 0:
            return ref
    raise ValueError(f"{path}: no commit to read")


def verify(document: dict, repo: dict, path: Path, current: bool) -> list[str]:
    name, bad = repo["name"], []
    covers: list[str] = [item["signal"] for item in repo.get("not_interfaces", [])]
    for entry in document["boundaries"]:
        if entry["repository"] == name:
            covers += entry["source"].get("covers", [])
            wanted = {item["path"]: item["sha256"] for item in entry["source"]["evidence"] if "path" in item}
            text = blobs(path, repo["revision"], list(wanted))
            for file, digest in wanted.items():
                if file not in text:
                    bad.append(f"{entry['id']}: {file} is not in {name} at its pinned revision")
                elif hashlib.sha256(text[file]).hexdigest() != digest:
                    bad.append(f"{entry['id']}: {file} does not match its recorded SHA-256")
        for member in entry.get("members", []):
            if member["repository"] == name:
                covers += member.get("covers", entry["source"].get("member_covers", []))
    declared = signals(path, default_branch(path) if current else repo["revision"])
    for signal in sorted(declared):
        if not any(fnmatch.fnmatchcase(signal, pattern) for pattern in covers):
            bad.append(f"{name}: {signal} is a machine interface no boundary covers")
    if not current:
        for pattern in covers:
            if not any(fnmatch.fnmatchcase(signal, pattern) for signal in declared):
                bad.append(f"{name}: covered pattern {pattern} matches nothing in the source")
    return bad


# --- readable summary -----------------------------------------------------------------

def render(data: dict) -> str:
    total = counts(data)
    withheld = data["withheld"]
    lines = [
        "# Estate interface inventory (EC-01)",
        "",
        "<!-- Generated by scripts/estate_interfaces.py --write-summary. Do not edit by hand. -->",
        "",
        data["statement"],
        "",
        f"The records are in [estate-interface-inventory.json](estate-interface-inventory.json), captured "
        f"{data['captured_at']}. They cover public GitHub repositories only. A value nobody established says "
        "`unknown`.",
        "",
        "## Counts",
        "",
        "| What | Count |",
        "|---|---:|",
        f"| Public repositories listed | {total['repositories_listed']} |",
        f"| Boundaries | {total['boundaries']} |",
        f"| Repository memberships in shared families | {total['family_members']} |",
    ]
    lines += [f"| Disposition: {name} | {total['dispositions'][name]} |" for name in DISPOSITIONS]
    lines += [
        f"| Consumers known | {total['consumer_population']['known']} |",
        f"| Consumers searched for in source only | {total['consumer_population']['source-search-only']} |",
        f"| Consumers unknown | {total['consumer_population']['unknown']} |",
        f"| Retirement wanted but blocked | {total['retirement_candidates_blocked']} |",
        f"| Boundaries whose owner task EC-19 must commission | {total['implementation_to_commission']} |",
        f"| Consumer groups whose owner task EC-19 must commission | {total['consumer_groups_to_commission']} |",
        f"| Withheld: private repositories | {withheld['repositories']} |",
        f"| Withheld: boundaries of private repositories | {withheld['boundaries']} |",
        f"| Withheld: consumer groups seen live or in private source | {withheld['consumer_groups']} |",
        f"| Withheld: October records claimed by those boundaries | {withheld['prior_records']} |",
        "",
        "## What this does not establish",
        "",
        *[f"- {gap}" for gap in data["gaps"]],
        "",
        "## One writer and rollback",
        "",
        data["migration_rule"],
        "",
        "## Boundaries",
        "",
    ]
    for repo in data["repositories"]:
        rows = [e for e in data["boundaries"] if e["repository"] == repo["name"]]
        if not rows:
            continue
        lines += [f"### {repo['name']}", "",
                  "| Boundary | Disposition | Owner task | Consumers |", "|---|---|---|---|"]
        for entry in rows:
            blocked = " (retirement blocked)" if "retirement_candidate" in entry else ""
            task = entry["implementation_item"]
            task = "EC-19 to commission" if task.startswith(COMMISSION) else task
            lines.append(f"| `{entry['id']}`: {entry['name']} | {entry['disposition']}{blocked} | {task} "
                         f"| {entry['consumers']['population']} |")
        lines.append("")
    lines += ["## Repositories without a boundary of their own", ""]
    holders = {e["repository"] for e in data["boundaries"]}
    for repo in data["repositories"]:
        if repo["name"] not in holders:
            reason = repo.get("no_interface_reason") or "Only in the shared families above."
            lines.append(f"- `{repo['name']}`: {reason}")
    lines += [
        "",
        "## Check",
        "",
        "`agentops estate-interfaces` checks the file by itself and runs in CI. The complete inventory is private. On "
        "a host that has it, this compares it with the estate, then writes the public files from it:",
        "",
        "```bash",
        f"gh repo list {OWNER} --limit 300 --json name,visibility > /tmp/forge.json",
        "agentops estate-interfaces --complete /path/to/complete.json --discover /projects/dev \\",
        "  --forge-list /tmp/forge.json --verify-source /projects/dev",
        "agentops estate-interfaces --complete /path/to/complete.json --publish",
        "```",
        "",
        "Publishing asks GitHub which repositories are public and withholds every other one. Read the text before "
        "publishing: a check cannot recognise a private fact that names no repository.",
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("inventory", nargs="?", type=Path, default=INVENTORY)
    parser.add_argument("--complete", type=Path, metavar="FILE", help="the private, complete inventory")
    parser.add_argument("--publish", action="store_true",
                        help="write the public inventory and summary from --complete")
    parser.add_argument("--confirm", action="store_true",
                        help="ask GitHub whether every listed repository is public now")
    parser.add_argument("--discover", type=Path, metavar="DIR")
    parser.add_argument("--forge-list", type=Path, metavar="FILE")
    parser.add_argument("--verify-source", type=Path, metavar="DIR")
    parser.add_argument("--current", action="store_true",
                        help="look for undeclared interfaces at each fetched default branch, not the pin")
    parser.add_argument("--write-summary", action="store_true")
    args = parser.parse_args(argv)
    if args.publish and not args.complete:
        parser.error("--publish needs --complete")
    summary = args.inventory.with_suffix(".md")
    try:
        complete = json.loads(args.complete.read_text()) if args.complete else None
        bad = check(complete, complete=True) if complete else []
        if args.publish and not bad:
            forge = forge_public()
            data = publish(complete, forge)
            bad = guard(data, complete, forge) + check(data)
            if not bad:
                args.inventory.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n")
                summary.write_text(render(data))
        elif not args.publish:
            data = json.loads(args.inventory.read_text())
            if args.write_summary:
                data["counts"] = counts(data)
                args.inventory.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n")
                summary.write_text(render(data))
            bad += check(data)
            if args.confirm:
                forge = forge_public()
                bad += [f"{repo['name']}: the forge does not confirm it is public"
                        for repo in data["repositories"] if not confirmed(repo, forge)]
            if not bad and (not summary.is_file() or summary.read_text() != render(data)):
                bad.append(f"{summary.name} is stale: run with --write-summary")
        else:
            data = complete
        more, notes = compare(complete or data, args)
    except (OSError, ValueError, KeyError) as exc:
        print(f"estate interfaces: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    for line in notes:
        print(line)
    for line in bad + more:
        print(f"REFUSED {line}", file=sys.stderr)
    total = counts(data)
    print(f"{total['boundaries']} boundaries in {total['repositories_listed']} repositories, "
          f"{len(bad + more)} refused; consumers unknown for "
          f"{sum(b['consumers'].get('population') == 'unknown' for b in data['boundaries'])}")
    return 1 if bad or more else 0


if __name__ == "__main__":
    sys.exit(main())
