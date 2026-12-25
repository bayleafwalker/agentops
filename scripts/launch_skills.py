#!/usr/bin/env python3
"""Compare the skills a worker would load with their reviewed version, before the worker starts.

The reviewed version is the commit where the branch left the remote default branch. A skill that
was changed, dropped or added since then, or whose referenced files changed, stops the launch
unless the caller accepts it by name. The comparison itself is `skill_boundary.compare`.

Only skills inside the repository are compared. Skills, plugins and hooks of the host are not.
"""
from __future__ import annotations

import functools
import os
from pathlib import Path
import subprocess
import tempfile
import time
from typing import Any

import skill_boundary

ROOTS = (".claude/skills", ".agents/skills", ".codex/skills", ".opencode/skills", ".opencode/skill")
# A new commit alone gives these for a skill that refers to files outside its directory: what those
# files use in turn is unknown. The skill did not change, so the launch goes on and records them.
UNVERIFIED = {"revision-changed-with-external-dependencies", "repository-not-clean-with-external-dependencies"}
ACCEPTED_CLASSES = list(skill_boundary.UNDISCOVERED_DEPENDENCY_CLASSES)


class SkillsChanged(ValueError):
    """The launch must not start. The text says which skills and what to do."""


def _git(cwd: Path, *args: str) -> str | None:
    result = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=cwd, text=True, capture_output=True)
    return result.stdout.strip() if result.returncode == 0 else None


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


def _skills(repo: Path, start: Path, named: list[str]) -> dict[str, Path]:
    """Load location -> skill directory, for each directory from `start` up to the repository root."""
    found = {name: (repo / name).resolve() for name in named if (repo / name / "SKILL.md").is_file()}
    for level in (start, *start.parents):
        for root in ROOTS:
            seen: set[Path] = set()
            for current, dirs, names in os.walk(level / root, followlinks=True):
                real = Path(current).resolve()
                if real in seen:
                    dirs[:] = []
                    continue
                seen.add(real)
                dirs.sort()
                if "SKILL.md" in names:
                    found[Path(current).relative_to(repo).as_posix()] = real
            if (level / root).is_dir():  # a link that leads nowhere loads nothing, but was a skill once
                for entry in (level / root).iterdir():
                    if entry.is_symlink() and not entry.exists():
                        found.setdefault(entry.relative_to(repo).as_posix(), entry)
        if level == repo:
            return found
    return found


def _inventories(repo: Path, skills: dict[str, Path], modes_count: bool) -> dict[str, dict[str, Any] | str]:
    """Load location -> inventory, or why there is none. One inventory for each skill directory."""
    git, by_directory = functools.cache(skill_boundary._git), {}
    for skill in set(skills.values()):
        links = [k for k, v in skills.items() if v == skill and repo / k != skill]
        try:
            found = skill_boundary.inventory(skill, repo_root=repo, load_paths=links, git=git)
            by_directory[skill] = found if modes_count else _without_modes(found)
        except (OSError, ValueError) as exc:
            by_directory[skill] = f"cannot be read: {exc}"
    return {location: by_directory[skill] for location, skill in skills.items()}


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


def add_arguments(parser: Any) -> None:
    parser.add_argument("--accept-skill", action="append", default=[], metavar="NAME",
                        help="start although this skill differs from its reviewed version (repeatable)")
    parser.add_argument("--skills-base", metavar="COMMIT",
                        help="reviewed version of the skills (default: where the branch left the remote default branch)")


def check(worktree: Path, *, base: str | None = None, accept: list[str] | None = None,
          named: list[str] | None = None) -> dict[str, Any]:
    """What was compared, for the launch record. Raises SkillsChanged when the launch must stop.

    `named` are skill directories, relative to the repository, that the prompt itself points at.
    """
    started = time.monotonic()
    top = _git(worktree, "rev-parse", "--show-toplevel")
    if not top:
        raise SkillsChanged(f"not a git worktree: {worktree}")
    repo, start = Path(top).resolve(), worktree.resolve()
    named = named or []
    now = _skills(repo, start, named)
    commit = reviewed_commit(repo, base)
    if commit is None:
        if now:
            raise SkillsChanged(f"no reviewed version of {len(now)} skills to compare with: the repository has no "
                                "remote default branch. Name one with --skills-base COMMIT")
        return {"reviewed": None, "compared": 0, "accepted": {}, "unverified": [], "seconds": 0.0}
    changed: dict[str, list[str]] = {}
    unverified: list[str] = []
    levels = ["", *(f"{p.relative_to(repo).as_posix()}/" for p in (start, *start.parents)
                    if p != repo and repo in p.parents)]
    before: dict[str, Path] = {}
    if now or _git(repo, "ls-tree", "--name-only", commit, "--", *named, *(level + root for level in levels for root in ROOTS)):
        with tempfile.TemporaryDirectory(prefix="agentops-reviewed-skills-") as temp:
            old = Path(temp).resolve() / "repo"
            if (_git(repo, "clone", "-q", "--shared", "--no-checkout", str(repo), str(old)) is None
                    or _git(old, "checkout", "-q", "--detach", commit) is None):
                raise SkillsChanged(f"cannot check out the reviewed version {commit[:12]} to compare the skills")
            before = _skills(old, old / start.relative_to(repo), named)
            modes_count = _git(repo, "config", "--get", "--type=bool", "core.fileMode") != "false"
            reviewed_all = _inventories(old, before, modes_count)
            current_all = _inventories(repo, now, modes_count)
            for location in sorted(before.keys() | now.keys()):
                if location not in now:
                    changed[location] = ["dropped"]
                    continue
                if location not in before:
                    changed[location] = ["added"]
                    continue
                reviewed, current = reviewed_all[location], current_all[location]
                if isinstance(current, str) or isinstance(reviewed, str):
                    changed[location] = [current if isinstance(current, str) else f"reviewed version {reviewed}"]
                    continue
                # What compare already says about the reviewed version itself is not a change.
                try:
                    new = _reasons(reviewed, current) - _reasons(reviewed, reviewed)
                except ValueError as exc:
                    changed[location] = [f"cannot be compared: {exc}"]
                    continue
                # A reference that now meets a file git ignores, such as .envrc: local setup, not a change.
                loose = {(code, detail) for code, detail in new if code in UNVERIFIED or (
                    code == "dependency-added" and _git(repo, "check-ignore", "-q", "--", detail) is not None)}
                if loose:
                    unverified.append(location)
                stops = sorted(f"{code}: {detail}" for code, detail in new - loose)
                if stops:
                    changed[location] = stops
    names = set(accept or ())
    accepted = {k: v for k, v in changed.items() if Path(k).name in names or k in names}
    unused = names - {n for k in accepted for n in (k, Path(k).name)}
    refused = {k: v for k, v in changed.items() if k not in accepted}
    if refused:
        lines = [f"  {k}: {'; '.join(v[:3])}{f' (and {len(v) - 3} more)' if len(v) > 3 else ''}" for k, v in refused.items()]
        flags = " ".join(f"--accept-skill {name}" for name in sorted({Path(k).name for k in refused}))
        raise SkillsChanged(f"{len(refused)} of {len(before.keys() | now.keys())} skills differ from the reviewed version "
                            f"{commit[:12]}; nothing was started\n" + "\n".join(lines)
                            + f"\nIf these changes are meant to be loaded, add: {flags}")
    if unused:
        raise SkillsChanged(f"--accept-skill names no changed skill: {', '.join(sorted(unused))}")
    return {"reviewed": commit, "compared": len(before.keys() | now.keys()), "accepted": accepted,
            "unverified": unverified, "seconds": round(time.monotonic() - started, 2)}
