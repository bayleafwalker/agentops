#!/usr/bin/env python3
"""Compare the skills a worker would load with their reviewed version, before the worker starts.

The reviewed version is the commit where the branch left the remote default branch. A skill that
was changed, dropped or added since then, or whose referenced files changed, stops the launch
unless the caller accepts it by name. The comparison itself is `skill_boundary.compare`.

Only skills inside the repository are compared, those of plugin packages below its root included.
Installed skills, plugins and hooks of the host are not.
"""
from __future__ import annotations

import functools
import json
import os
import re
from pathlib import Path
import subprocess
import tempfile
import time
from typing import Any, Iterator

import skill_boundary

ROOTS = (".claude/skills", ".agents/skills", ".codex/skills", ".opencode/skills", ".opencode/skill")
# Single files that load as a command: every *.md below these.
COMMANDS = (".claude/commands", ".opencode/commands", ".opencode/command")
# OpenCode loads more skill directories and addresses from `skills` in these.
UNREADABLE = "not JSON"
CONFIGS = ("opencode.json", "opencode.jsonc", ".opencode/opencode.json", ".opencode/opencode.jsonc")
# A new commit alone gives these for a skill that refers to files outside its directory: what those
# files use in turn is unknown. The skill did not change, so the launch goes on and records them.
UNVERIFIED = {"revision-changed-with-external-dependencies", "repository-not-clean-with-external-dependencies"}
ACCEPTED_CLASSES = list(skill_boundary.UNDISCOVERED_DEPENDENCY_CLASSES)


class SkillsChanged(ValueError):
    """The launch must not start. The text says which skills and what to do."""


def _git(cwd: Path, *args: str, stdin: str | None = None) -> str | None:
    try:
        result = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "core.quotePath=false", *args], cwd=cwd,
                                input=stdin, text=True, errors="surrogateescape", capture_output=True, timeout=60,
                                env=skill_boundary.git_environment())
    except subprocess.TimeoutExpired as exc:
        raise SkillsChanged(f"git did not finish within 60 seconds in {cwd}, nothing was started") from exc
    return result.stdout.strip() if result.returncode == 0 else None


def _had_packages(repo: Path, commit: str) -> bool:
    """Did the reviewed version have a plugin package? Its skills may all be gone now."""
    names = _git(repo, "ls-tree", "-r", "--name-only", commit)
    return any(f"/{manifest}" in (names or "") for manifest in skill_boundary.PLUGIN_MANIFESTS)


def reviewed_commit(repo: Path, base: str | None) -> str | None:
    if base:
        commit = _git(repo, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}")
        if commit is None:
            raise SkillsChanged(f"--skills-base is not a commit here: {base}")
        return commit
    for name in ("refs/remotes/origin/HEAD", "refs/remotes/origin/main", "refs/remotes/origin/master"):
        commit = _git(repo, "merge-base", "HEAD", name)
        if commit:
            return commit
    return None


def _raise(error: OSError) -> None:
    raise error


def _levels(repo: Path, start: Path) -> list[Path]:
    return [level for level in (start, *start.parents) if level == repo or repo in level.parents]


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, (list, dict)):
        for item in value.values() if isinstance(value, dict) else value:
            yield from _strings(item)


def _json(text: str) -> Any:
    """JSON, also with the comments and trailing commas that OpenCode allows."""
    string = r'("(?:\\.|[^"\\])*")'
    text = re.sub(string + r"|//[^\n]*|/\*.*?\*/", lambda m: m[1] or " ", text, flags=re.DOTALL)
    return json.loads(re.sub(string + r"|,(?=\s*[}\]])", lambda m: m[1] or "", text))


def _walk(root: Path) -> Iterator[tuple[Path, list[str]]]:
    """Every directory below `root` with its file names, through links, each real directory once."""
    seen: set[Path] = set()
    for current, dirs, names in os.walk(root, followlinks=True, onerror=_raise) if root.is_dir() else ():
        real = Path(current).resolve()
        if real in seen:
            dirs[:] = []
            continue
        seen.add(real)
        dirs.sort()
        yield Path(current), names


def _configured(repo: Path, start: Path, home: Path) -> tuple[dict[str, str], list[Path], list[str]]:
    """What OpenCode's own configuration adds: its text by location, directories here, and
    the locations that also name something that is not a directory here.

    `home` is the worktree that absolute paths mean, also when `repo` is its reviewed version."""
    texts: dict[str, str] = {}
    directories: list[Path] = []
    elsewhere: list[str] = []
    for level in _levels(repo, start):
        for config in (level / name for name in CONFIGS):
            if not config.is_file():
                continue
            location = f"{config.relative_to(repo).as_posix()}:skills"
            try:
                value = _json(config.read_text())
                value = value.get("skills") if isinstance(value, dict) else None
            except ValueError:
                texts[location] = UNREADABLE
                continue
            if value is None:
                continue
            texts[location] = json.dumps(value, sort_keys=True)
            for entry in _strings(value):
                if home in Path(os.path.normpath(entry)).parents:
                    entry = repo / Path(os.path.normpath(entry)).relative_to(home)
                places = {Path(os.path.normpath(root / entry)) for root in (config.parent, level, start)}
                inside = [p for p in places if (p == repo or repo in p.parents) and p.is_dir()]
                directories += inside
                if not inside:
                    elsewhere.append(location)
    return texts, directories, elsewhere


def _package_skills(repo: Path) -> list[Path]:
    """The `skills` directory of every plugin package below the repository root.

    A package at the root is left out: its comparison would cover every file of the repository.
    """
    listed = _git(repo, "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--",
                  *(f"*/{manifest}" for manifest in skill_boundary.PLUGIN_MANIFESTS))
    if listed is None:
        if _git(repo, "rev-parse", "--show-toplevel") is None:
            return []  # git finds no repository here, so there is no listing to fail
        raise SkillsChanged(f"cannot list the plugin packages, nothing was started: {repo}")
    return sorted({(repo / name).parents[1] / "skills" for name in listed.split("\0") if name})


def _skills(repo: Path, start: Path, named: list[str], extra: list[Path]) -> dict[str, Path]:
    """Load location -> skill directory or single file, from `start` up to the repository root."""
    found = {name: (repo / name).resolve() for name in named if (repo / name / "SKILL.md").is_file()}
    levels = _levels(repo, start)
    for root in [*(level / name for level in levels for name in ROOTS), *extra]:
        for current, names in _walk(root):
            if "SKILL.md" in names:
                found[current.relative_to(repo).as_posix()] = current.resolve()
        for entry in root.iterdir() if root.is_dir() else ():
            dangling = entry.is_symlink() and not entry.exists()  # loads nothing, but was a skill once
            if dangling or (entry.suffix == ".md" and entry.name != "SKILL.md" and entry.is_file()):
                found.setdefault(entry.relative_to(repo).as_posix(), entry if dangling else entry.resolve())
    for root in _package_skills(repo):
        for current, names in _walk(root):
            if "SKILL.md" in names:
                found[current.relative_to(repo).as_posix()] = current.resolve()
    for root in (level / name for level in levels for name in COMMANDS):
        for current, names in _walk(root):
            for path in (current / name for name in names if name.endswith(".md")):
                found[path.relative_to(repo).as_posix()] = path.resolve()
    return found


def _inventories(repo: Path, skills: dict[str, Path], before: dict[str, Path],
                 modes_count: bool) -> dict[str, dict[str, Any] | str]:
    """Load location -> inventory, or why there is none. One inventory for each skill directory."""
    git, by_directory = functools.cache(skill_boundary._git), {}
    for skill in {path for path in skills.values() if not path.is_file()}:
        links = [k for k, v in skills.items() if v == skill and repo / k != skill]
        try:
            found = skill_boundary.inventory(skill, repo_root=repo, load_paths=links, git=git)
            # A link that the reviewed version does not have is judged on its own, as an added location.
            found["load_paths"] = [link for link in found["load_paths"]
                                   if link["path"] in before or link["path"] not in skills]
            by_directory[skill] = found if modes_count else _without_modes(found)
        except (OSError, ValueError) as exc:
            by_directory[skill] = f"cannot be read: {exc}"
    return {location: by_directory[skill] for location, skill in skills.items() if skill in by_directory}


def _without_modes(inventory: dict[str, Any]) -> dict[str, Any]:
    """Git ignores the executable bit in this repository, so it says nothing about a change."""
    before = inventory["tree_sha256"]
    for item in [*inventory["files"], *(inventory["package"] or {}).get("files", [])]:
        item["executable"] = False
    inventory["tree_sha256"] = skill_boundary._tree_digest(inventory["files"])
    for link in inventory["load_paths"]:
        if link["tree_sha256"] == before:
            link["tree_sha256"] = inventory["tree_sha256"]
    return inventory


def _reasons(reviewed: dict[str, Any], current: dict[str, Any]) -> set[tuple[str, str]]:
    # The reviewed side is a clone of the same repository, so its origin is this directory.
    current = {**current, "source": {**current["source"], "origin": reviewed["source"]["origin"]}}
    # Review of the default branch accepted what the reviewed skill refers to and runs.
    def listed(*statuses: str) -> list[str]:
        return sorted({d["reference"] for d in reviewed["dependencies"] if d["status"] in statuses})

    grant = {"schema_version": skill_boundary.GRANT_SCHEMA, "host_policy_ref": "reviewed-default-branch",
             "host_policy_revision": reviewed["source"]["revision"], "granted_by": "review",
             "inventory": reviewed, "accepted_dynamic_references": listed("dynamic", "pattern-without-match"),
             "accepted_outside_references": listed("outside-repository"),
             "accepted_commands": reviewed["embedded_commands"], "accepted_unknown_classes": ACCEPTED_CLASSES}
    return {(r["code"], r["detail"]) for r in skill_boundary.compare(grant, current)["reasons"]}


def _trail(repo: Path, path: str) -> tuple[list[str], bool]:
    """The links on the way to `path` and where it ends; False when that is outside the repository."""
    links: list[str] = []
    rest, current = list(Path(path).parts), repo
    while rest:
        current = current / rest.pop(0)
        if current.is_symlink():
            links.append(current.relative_to(repo).as_posix())
            target = Path(os.path.normpath(current.parent / os.readlink(current)))
            if len(links) > 20 or repo not in target.parents:
                return links, False
            rest, current = [*target.relative_to(repo).parts, *rest], repo
    return [*links, current.relative_to(repo).as_posix()], True


def _pathspecs(repo: Path, skill: Path, dep: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Where git finds what a reference names, and the links that lead out of the repository."""
    if dep["path"] is not None:
        fixed, pattern = dep["path"], ""
    else:  # git's `*` also matches `/`, so this covers what is below a matched directory
        anchor = skill if dep["resolved_from"] == "skill-relative" else repo
        whole = os.path.normpath(anchor / skill_boundary._unprefixed(dep["reference"])[0])
        fixed, _, pattern = os.path.relpath(whole[:whole.index("*")] + "x", repo).rpartition("/")
        pattern = pattern[:-1] + whole[whole.index("*"):]
    paths, inside = _trail(repo, fixed)
    if not inside:
        return [f":(literal){path}" for path in paths], [fixed]
    if pattern:
        prefix = "" if paths[-1] == "." else re.sub(r"([*?\[\\])", r"\\\1", paths[-1]) + "/"
        return [*(f":(literal){path}" for path in paths[:-1]), f":(top){prefix}{pattern}"], []
    return [f":(literal){path}" for path in paths], []


def _undigested(repo: Path, skill: Path, commit: str, reviewed: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Referenced directories and links have no digest in the inventory: ask git what changed there.

    Returns what stops the launch, and what is only recorded. An edited or removed file stops it. A
    new one does not: skills also name the directories they write to, and those grow with normal work.
    """
    changes: list[str] = []
    recorded: list[str] = []
    for dep in reviewed["dependencies"]:
        if dep["status"] not in ("directory-not-digested", "refused-symlink"):
            continue
        reference = dep["reference"]
        edited: list[str] = []
        new: list[str] = []
        todo, outside = _pathspecs(repo, skill, dep)
        done: set[str] = set()
        while todo := [path for path in todo if path not in done]:
            done.update(todo)
            differs = _git(repo, "diff", "--name-status", "--no-renames", "--no-ext-diff",
                           "--ignore-submodules=none", commit, "--", *todo)
            untracked = _git(repo, "ls-files", "--others", "--directory", "--no-empty-directory", "--", *todo)
            tracked = _git(repo, "ls-files", "-s", "--", *todo)
            if differs is None or untracked is None or tracked is None:
                edited.append("not comparable")
                break
            states = [line.split("\t", 1) for line in differs.splitlines()]
            edited += [name for state, name in states if state != "A"]
            new += [name for state, name in states if state == "A"] + untracked.splitlines()
            todo = []
            for link in (line.split("\t", 1)[1] for line in tracked.splitlines() if line.startswith("120000")):
                paths, inside = _trail(repo, link)
                todo += [f":(literal){path}" for path in paths]
                outside += [] if inside else [link]
        for found, code, target in ((edited, "referenced-files-changed", changes),
                                    (new, "referenced-files-new", recorded),
                                    (outside, "link-leaves-repository", recorded)):
            if found := sorted(set(found)):
                more = f" and {len(found) - 1} more" if len(found) > 1 else ""
                target.append(f"{code}: {reference} ({found[0]}{more})")
    return changes, recorded


def add_arguments(parser: Any) -> None:
    parser.add_argument("--accept-skill", action="append", default=[], metavar="NAME",
                        help="start although this skill differs from its reviewed version (repeatable)")
    parser.add_argument("--skills-base", metavar="COMMIT",
                        help="reviewed version of the skills (default: where the branch left the remote default branch)")


def report(result: dict[str, Any]) -> str:
    """One line for launchers that keep no record of their own."""
    parts = [f"skills: {result['compared']} compared with {(result['reviewed'] or 'nothing')[:12]}"]
    parts += [f"{key}: {', '.join(result[key])}" for key in ("accepted", "unverified") if result[key]]
    return "; ".join(parts)


def check(worktree: Path, *, base: str | None = None, accept: list[str] | None = None,
          named: list[str] | None = None) -> dict[str, Any]:
    """What was compared, for the launch record. Raises SkillsChanged when the launch must stop.

    `named` are skill directories, relative to the repository, that the prompt itself points at.
    """
    started = time.monotonic()
    try:
        result = _check(worktree, base, set(accept or ()), named or [])
    except OSError as exc:
        raise SkillsChanged(f"the skills cannot be compared, nothing was started: {exc}") from exc
    return {**result, "base": base, "seconds": round(time.monotonic() - started, 2)}


def _check(worktree: Path, base: str | None, accept: set[str], named: list[str]) -> dict[str, Any]:
    if not worktree.is_dir():
        raise SkillsChanged(f"not a directory: {worktree}")
    top = _git(worktree, "rev-parse", "--show-toplevel")
    start = worktree.resolve()
    repo = Path(top).resolve() if top else start
    texts, extra, elsewhere = _configured(repo, start, repo)
    now = _skills(repo, start, named, extra)
    commit = reviewed_commit(repo, base) if top else None
    changed: dict[str, list[str]] = {}
    unverified = {location: ["names-something-outside-the-repository"] for location in elsewhere}
    everything = now.keys() | texts.keys()
    if commit is None:
        why = "the repository has no remote default branch" if top else "this is not a git worktree"
        changed = {location: [f"no reviewed version: {why}"] for location in everything}
    elif everything or _git(repo, "ls-tree", "--name-only", commit, "--", *named, *(
            (level / name).relative_to(repo).as_posix() for level in _levels(repo, start)
            for name in (*ROOTS, *COMMANDS, *CONFIGS))) or _had_packages(repo, commit):
        with tempfile.TemporaryDirectory(prefix="agentops-reviewed-skills-") as temp:
            old = Path(temp).resolve() / "repo"
            if (_git(repo, "clone", "-q", "--shared", "--no-checkout", str(repo), str(old)) is None
                    or _git(old, "checkout", "-q", "--detach", commit) is None):
                raise SkillsChanged(f"cannot check out the reviewed version {commit[:12]} to compare the skills")
            _keep_local_excludes(repo, old)
            changed, loose, everything = _compare(repo, old, start, commit, named, now, texts)
            unverified.update(loose)
    accepted = {k: v for k, v in changed.items() if Path(k).name in accept or k in accept}
    unused = accept - {n for k in accepted for n in (k, Path(k).name)}
    refused = {k: v for k, v in changed.items() if k not in accepted}
    if refused:
        lines = [f"  {k}: {'; '.join(v[:3])}{f' (and {len(v) - 3} more)' if len(v) > 3 else ''}"
                 for k, v in sorted(refused.items())]
        flags = " ".join(f"--accept-skill {name}" for name in sorted({Path(k).name for k in refused}))
        state = f"differ from the reviewed version {commit[:12]}" if commit else "have no reviewed version"
        other = ". Or name a reviewed version with --skills-base COMMIT" if top and not commit else ""
        raise SkillsChanged(f"{len(refused)} of {len(everything)} skills {state}; nothing was started\n"
                            + "\n".join(lines) + f"\nIf these changes are meant to be loaded, add: {flags}{other}")
    if unused:
        raise SkillsChanged(f"--accept-skill names no changed skill: {', '.join(sorted(unused))}")
    return {"reviewed": commit, "compared": len(everything), "accepted": accepted,
            "unverified": {k: v for k, v in sorted(unverified.items()) if k not in accepted}}


def _keep_local_excludes(repo: Path, old: Path) -> None:
    """.git/info/exclude is setup of this host and not part of any branch."""
    path = _git(repo, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude")
    if path and Path(path).is_file():
        (old / ".git/info").mkdir(exist_ok=True)
        (old / ".git/info/exclude").write_bytes(Path(path).read_bytes())


def _compare(repo: Path, old: Path, start: Path, commit: str, named: list[str], now: dict[str, Path],
             texts: dict[str, str]) -> tuple[dict[str, list[str]], dict[str, list[str]], set[str]]:
    """What changed, what could not be verified, and every location on either side."""
    changed: dict[str, list[str]] = {}
    unverified: dict[str, list[str]] = {}
    old_start = old / start.relative_to(repo)
    old_texts, extra, _ = _configured(old, old_start, repo)
    before = _skills(old, old_start, named, extra)
    for location in old_texts.keys() | texts.keys():
        if texts.get(location) == UNREADABLE:
            changed[location] = ["cannot be read as JSON, so it may name skills"]
        elif old_texts.get(location) != texts.get(location):
            changed[location] = ["the skill directories or addresses in this file changed"]
    modes_count = _git(repo, "config", "--get", "--type=bool", "core.fileMode") != "false"
    reviewed_all = _inventories(old, before, before, modes_count)
    current_all = _inventories(repo, now, before, modes_count)
    for location in before.keys() - now.keys():
        changed[location] = ["dropped"]
    for location in sorted(before.keys() & now.keys()):
        if before[location].is_file() or now[location].is_file():
            # A single file has no inventory, so what it refers to is not followed.
            if (before[location].is_file() and now[location].is_file()
                    and before[location].read_bytes() == now[location].read_bytes()):
                unverified[location] = ["references-not-followed"]
            else:
                changed[location] = ["file-changed"]
            continue
        reviewed, current = reviewed_all[location], current_all[location]
        if isinstance(current, str) or isinstance(reviewed, str):
            changed[location] = [current if isinstance(current, str) else f"reviewed version {reviewed}"]
            continue
        # What compare already says about the reviewed version itself is not a change. It says it of
        # a directory or link whatever is in there, so git compares those.
        try:
            new = _reasons(reviewed, current) - _reasons(reviewed, reviewed)
        except ValueError as exc:
            changed[location] = [f"cannot be compared: {exc}"]
            continue
        stops, recorded = _undigested(repo, now[location], commit, reviewed)
        # A reference that now meets a file git ignores by the reviewed rules, such as .envrc, is local
        # setup and not a change.
        # A directory that was not there at review is new, like a file in it.
        present = {d["reference"] for d in reviewed["dependencies"] if d["status"] != "missing"}
        loose = {(code, detail) for code, detail in new if code in UNVERIFIED or (
            code == "dependency-directory-not-digested" and detail not in present) or (
            code == "dependency-added" and _git(old, "check-ignore", "-q", "--", detail) is not None)}
        if recorded := [*recorded, *sorted(f"{code}: {detail}" for code, detail in loose)]:
            unverified[location] = recorded
        if stops := [*stops, *sorted(f"{code}: {detail}" for code, detail in new - loose)]:
            changed[location] = stops
    same = {(Path(k).name, now[k]) for k in before.keys() & now.keys() if k not in changed}
    for location in now.keys() - before.keys():
        if (Path(location).name, now[location]) in same:  # one more link to a skill that did not change
            unverified[location] = ["one-more-link-to-a-reviewed-skill"]
        else:
            changed[location] = ["added"]
    return changed, unverified, before.keys() | now.keys() | old_texts.keys() | texts.keys()
