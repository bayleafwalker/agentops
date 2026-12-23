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
* a private repository whose name this checkout does not already publish, or
  any source detail about one.

With local checkouts it also compares the inventory with the estate itself:

* `--discover DIR` finds Git checkouts and refuses one the inventory lacks;
* `--forge-list FILE` does the same for `gh repo list --json name,visibility`,
  and refuses a repository recorded with the wrong visibility;
* `--verify-source DIR` re-reads each evidence file at its pinned revision and
  refuses an entry point, HTTP or MCP server, schema, hook, script, job or
  plugin in the source that no boundary covers. `--current` looks at the fetched
  default branch instead of the pin, to find interfaces added since.

`--private FILE` adds the companion for private repositories; it stays outside
this repository. `--write-summary` rewrites the readable summary and the counts.
Source is read from Git objects only. Exit 0 when everything passes, 1 otherwise.
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
import subprocess
import sys
import tomllib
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
    hidden = bool(repo) and repo.get("visibility") != "public" and not repo.get("companion")
    for item in evidence:
        if "document" in item:
            path = root / item["document"]
            if not path.is_file():
                bad.append(f"{label}: evidence document {item['document']} does not exist")
        elif not item.get("path") or not re.fullmatch(r"[0-9a-f]{64}", item.get("sha256", "")):
            bad.append(f"{label}: evidence needs a document, or a path and its SHA-256")
        elif hidden:
            bad.append(f"{label}: source detail of a private repository belongs in the companion")
    if hidden:
        if source.get("revision") != PRIVATELY or source.get("covers"):
            bad.append(f"{label}: source detail of a private repository belongs in the companion")
    elif repo and source.get("revision") != repo.get("revision"):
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


def check(data: dict, root: Path = ROOT, companion: dict | None = None) -> list[str]:
    bad: list[str] = []
    for title, document in (("inventory", data), ("companion", companion)):
        if document is not None and document.get("schema") != SCHEMA:
            return [f"{title}: schema must be {SCHEMA}"]
    listed = data.get("repositories", [])
    entries = list(data.get("boundaries", []))
    if companion:
        for repo in companion.get("repositories", []):
            repo["companion"] = True
        withheld = sum(not repo.get("named_publicly") for repo in companion["repositories"])
        stated = data.get("withheld", {}).get("repositories")
        if withheld != stated:
            bad.append(f"inventory withholds {stated} private repositories, the companion has {withheld}")
        private_ids = {b.get("id") for b in companion.get("boundaries", [])}
        bad += [f"{name}: in both documents" for name in private_ids & {b.get("id") for b in entries}]

    for document in (data, companion or {}):
        repos = {repo.get("name"): repo for repo in document.get("repositories", [])}
        found = document.get("boundaries", [])
        if len(repos) != len(document.get("repositories", [])):
            bad.append("a repository is listed twice")
        for name, count in Counter(entry.get("id") for entry in found).items():
            if count > 1:
                bad.append(f"{name}: listed {count} times")
        holders = {entry.get("repository") for entry in found}
        holders |= {member["repository"] for entry in found for member in entry.get("members", [])}
        for name, repo in repos.items():
            if unset(repo.get("owner")):
                bad.append(f"{name}: repository has no owner")
            if name not in holders and unset(repo.get("no_interface_reason")):
                bad.append(f"{name}: no boundary, and no reason for having none")
            if repo.get("companion") or repo.get("visibility") == "public":
                if not REVISION.match(repo.get("revision") or "") and unset(repo.get("no_revision_reason")):
                    bad.append(f"{name}: needs a full source revision, or a reason for having none")
            elif repo.get("visibility") != "private":
                bad.append(f"{name}: visibility must be public or private")
            else:
                if repo.get("revision") != PRIVATELY:
                    bad.append(f"{name}: a private revision belongs in the companion")
                published = root / (repo.get("published_in") or "missing")
                if not published.is_file() or not re.search(
                        rf"(?<![\w-]){re.escape(name)}(?![\w-])", published.read_text(errors="replace")):
                    bad.append(f"{name}: private, and published_in does not already name it")
        for entry in found:
            bad += _boundary(entry, repos, document.get("observations", {}), root)
            for member in entry.get("members", []):
                if member.get("repository") not in repos or unset(member.get("owner")):
                    bad.append(f"{entry.get('id')}: member {member.get('repository')} needs a listed "
                               "repository and an owner")
                elif document is data and repos[member["repository"]].get("visibility") != "public":
                    bad.append(f"{entry.get('id')}: member {member['repository']} is private; "
                               "record it in the companion")

    earlier: set[str] = set()
    for path, groups in PRIOR.items():
        document = json.loads((root / path).read_text())
        earlier |= {record["id"] for group in groups for record in document[group]}
    claimed = {record for entry in entries for record in entry.get("prior_records", [])}
    if len(earlier - claimed) != data.get("withheld", {}).get("prior_records", 0):
        bad += [f"{record}: earlier EC-01 record not claimed by any boundary"
                for record in sorted(earlier - claimed)]
    bad += [f"{record}: claimed, but no earlier EC-01 record has this id" for record in sorted(claimed - earlier)]
    if data.get("counts") != counts(data):
        bad.append("counts are stale: run with --write-summary")
    return bad


def counts(data: dict) -> dict:
    entries = data.get("boundaries", [])
    return {
        "repositories_listed": len(data.get("repositories", [])),
        "repositories_public": sum(r.get("visibility") == "public" for r in data.get("repositories", [])),
        "repositories_private_named": sum(r.get("visibility") == "private" for r in data.get("repositories", [])),
        "repositories_private_withheld": data.get("withheld", {}).get("repositories"),
        "boundaries": len(entries),
        "family_members": sum(len(e.get("members", [])) for e in entries),
        "dispositions": {d: sum(e.get("disposition") == d for e in entries) for d in DISPOSITIONS},
        "consumer_population": {p: sum((e.get("consumers") or {}).get("population") == p for e in entries)
                                for p in POPULATIONS},
        "live_observation": {s: sum((e.get("live_observation") or {}).get("state") == s for e in entries)
                             for s in LIVE_STATES},
        "retirement_candidates_blocked": sum("retirement_candidate" in e for e in entries),
        "implementation_to_commission": sum(
            str(e.get("implementation_item")).startswith(COMMISSION) for e in entries),
        "consumer_groups_to_commission": sum(
            str(c.get("migration_owner")).startswith(COMMISSION)
            for e in entries for c in (e.get("consumers") or {}).get("known", [])),
    }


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


def compare(data: dict, companion: dict | None, args: argparse.Namespace) -> tuple[list[str], list[str]]:
    bad, notes = [], []
    documents = [data] + ([companion] if companion else [])
    repos = [repo for document in documents for repo in document["repositories"]]
    known = set().union(*(names(repo) for repo in repos))
    hint = "" if companion else " (pass --private to include withheld repositories)"
    if args.discover:
        found = discover(args.discover, list(data.get("derived_checkouts", {})))
        for directory, origin in sorted(found.values()):
            if directory not in known and origin not in known:
                bad.append(f"discovered repository {directory} is missing from the inventory{hint}")
        notes.append(f"{len(found)} repositories discovered below {args.discover}")
    if args.forge_list:
        public = {name: repo["visibility"] for repo in data["repositories"]
                  for name in names(repo) if repo.get("forge", "github") == "github"}
        listed = json.loads(args.forge_list.read_text())
        for repo in listed:
            if repo["name"] not in known:
                bad.append(f"forge repository {repo['name']} is missing from the inventory{hint}")
            elif public.get(repo["name"], repo["visibility"].lower()) != repo["visibility"].lower():
                bad.append(f"{repo['name']}: recorded as {public[repo['name']]}, "
                           f"the forge says {repo['visibility'].lower()}")
        notes.append(f"{len(listed)} forge repositories compared")
    if args.verify_source:
        read = 0
        for document in documents:
            for repo in document["repositories"]:
                if not REVISION.match(repo.get("revision") or ""):
                    continue
                path = args.verify_source / repo.get("checkout", repo["name"])
                if not (path / ".git").exists():
                    notes.append(f"{repo['name']}: source not verified, no checkout")
                    continue
                problems = verify(document, repo, path, args.current)
                bad += problems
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
    public = [r for r in data["repositories"] if r["visibility"] == "public"]
    lines = [
        "# Estate interface inventory (EC-01)",
        "",
        "<!-- Generated by scripts/estate_interfaces.py --write-summary. Do not edit by hand. -->",
        "",
        data["statement"],
        "",
        f"The records are in [estate-interface-inventory.json](estate-interface-inventory.json), captured "
        f"{data['captured_at']}. Source revisions and live observations are separate fields, and a value nobody "
        "established says `unknown`.",
        "",
        "## Counts",
        "",
        "| What | Count |",
        "|---|---:|",
        f"| Repositories listed | {total['repositories_listed']} ({total['repositories_public']} public, "
        f"{total['repositories_private_named']} private and already named in this repository) |",
        f"| Private repositories, inventoried privately | {total['repositories_private_withheld']} |",
        f"| Boundaries | {total['boundaries']} |",
        f"| Repository memberships in shared families | {total['family_members']} |",
    ]
    lines += [f"| Disposition: {name} | {total['dispositions'][name]} |" for name in DISPOSITIONS]
    lines += [
        f"| Consumers known | {total['consumer_population']['known']} |",
        f"| Consumers searched for in source only | {total['consumer_population']['source-search-only']} |",
        f"| Consumers unknown | {total['consumer_population']['unknown']} |",
        f"| Observed live | {total['live_observation']['observed']} |",
        f"| Retirement wanted but blocked | {total['retirement_candidates_blocked']} |",
        f"| Boundaries whose owner task EC-19 must commission | {total['implementation_to_commission']} |",
        f"| Consumer groups whose owner task EC-19 must commission | {total['consumer_groups_to_commission']} |",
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
                  "| Boundary | Disposition | Owner task | Consumers | Live |", "|---|---|---|---|---|"]
        for entry in rows:
            blocked = " (retirement blocked)" if "retirement_candidate" in entry else ""
            task = entry["implementation_item"]
            task = "EC-19 to commission" if task.startswith(COMMISSION) else task
            lines.append(f"| `{entry['id']}`: {entry['name']} | {entry['disposition']}{blocked} | {task} "
                         f"| {entry['consumers']['population']} | {entry['live_observation']['state']} |")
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
        "`agentops estate-interfaces` checks the file by itself and runs in CI. On a host with the checkouts, this "
        "compares it with the estate:",
        "",
        "```bash",
        "gh repo list OWNER --limit 300 --json name,visibility > /tmp/forge.json",
        "agentops estate-interfaces --discover /projects/dev --forge-list /tmp/forge.json \\",
        "  --verify-source /projects/dev --private /path/to/companion.json",
        "```",
        "",
        f"{len(public)} public repositories are pinned to a source revision or say why they have none.",
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("inventory", nargs="?", type=Path, default=INVENTORY)
    parser.add_argument("--private", type=Path, metavar="FILE")
    parser.add_argument("--discover", type=Path, metavar="DIR")
    parser.add_argument("--forge-list", type=Path, metavar="FILE")
    parser.add_argument("--verify-source", type=Path, metavar="DIR")
    parser.add_argument("--current", action="store_true",
                        help="look for undeclared interfaces at each fetched default branch, not the pin")
    parser.add_argument("--write-summary", action="store_true")
    args = parser.parse_args(argv)
    summary = args.inventory.with_suffix(".md")
    try:
        data = json.loads(args.inventory.read_text())
        companion = json.loads(args.private.read_text()) if args.private else None
        if args.write_summary:
            data["counts"] = counts(data)
            args.inventory.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n")
            summary.write_text(render(data))
        bad = check(data, companion=companion)
        if not bad and (not summary.is_file() or summary.read_text() != render(data)):
            bad.append(f"{summary.name} is stale: run with --write-summary")
        more, notes = compare(data, companion, args)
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
