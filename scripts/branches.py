#!/usr/bin/env python3
"""Finished branches and worktrees of all repositories: report, remove weekly, list what needs a decision.

  agentops branches                    report only (it fetches, which refreshes remote-tracking refs)
  agentops branches --repo NAME        only this repository (repeatable)
  agentops branches --last             the saved report of the last full run, at once and offline
  agentops branches --apply            remove what the report calls removable
  agentops branches timer install      do that every week; way back: agentops branches timer remove

It covers every repository directly under the dev root and its remote `origin`. Removable is what

  is in main     the commit is in main on the server, or in the head of a pull request merged into
                 main, or each of its commits has an equal there, or merging it would change nothing;
  is not used    no program or container works in it, nothing installed names it, no open pull
                 request needs it, and it did not change for 3 days;
  loses nothing  no uncommitted file, no unfinished rebase, no ignored file except caches and build
                 folders (build, dist, bin, ...); those go without a copy, and the report names them.

--apply first writes the commits that main does not have to a Git bundle, then checks every item
again; a branch that moved stays. Way back: REPO/restore.sh in the folder that --apply prints has one
ready command for each branch, worktree and server branch. Run the lines you need, from the top down,
or the whole file with `sh`: a line for something that is still there fails and changes nothing.

A branch that should stay for good: git -C REPO config --add agentops.keep 'NAME-OR-PATTERN'

Exit status: 0 done, 1 something could not be read or removed, 2 wrong use.
"""
from __future__ import annotations

import argparse
import fcntl
import fnmatch
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import artifacts
import ci_wake
from operator_todo.user_timer import UserTimer

SCHEMA = "agentops-branches/v1"
IDLE_DAYS, DECIDE_DAYS = 3, 14
KEEP_COPIES, KEEP_COPY_DAYS = 6, 30  # a copy goes when it is neither among the last 6 nor this young
DAY = 86400
# One credential for a repository and all its pull requests: the broker makes one per call. It gets
# to curl by its input, so that it is in no command line.
FORGEJO_READ = r"""set -euo pipefail
ask() { printf 'header = "Authorization: token %s"\n' "$FJ_TOKEN" | curl -sfS -m 40 -K - "$1"; }
ask "$1"
for ((page = 1; page <= 400; page++)); do
  rows=$(ask "$1/pulls?state=all&limit=50&page=$page")
  if [[ $rows == "[]" ]]; then exit 0; fi
  printf '\n%s' "$rows"
done
echo "more than 20000 pull requests" >&2; exit 1"""
HOST_PID_NAMESPACE = "pid:[4026531836]"  # PROC_PID_INIT_INO; in any other one /proc hides programs
LONG_LIVED = {"main", "master", "develop", "gh-pages", "production", "staging", "release"}
# Ignored files that a removal may delete: caches wherever they are, build output only as a whole folder.
CACHES = re.compile(r"(^|/)(__pycache__|\.pytest_cache|\.ruff_cache|\.mypy_cache|\.hypothesis|\.venv|node_modules)(/|$)"
                    r"|\.py[co]$|\.tsbuildinfo$|(^|/)next-env\.d\.ts$")
BUILDS = re.compile(r"(^|/)(bin|obj|build|dist|target|\.next|\.astro|\.godot|\.tooling|\.tools|"
                    r"[^/]+\.egg-info)/$")
TOOL_STATE = re.compile(r"^\.(auditctl|sprintctl)/[^/]+\.db(-shm|-wal)?$")  # always changing in a main checkout
UNFINISHED = ("rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG")
TIMER = UserTimer(
    unit="agentops-branches", command="branches --apply", calendar="Mon 05:00", delay="1h", timeout=1800,
    purpose="Remove branches and worktrees that are in main",
    installed="Finished branches and worktrees are now removed every week.",
    removed="The timer is removed. The safety copies and the last report stay.")


class Problem(Exception):
    """Something could not be read or done; the text goes in the report."""


class NotServed(Problem):
    """The broker does not serve this repository. That is a setting, so it is told but not a failure."""


def state_dir() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "agentops" / "branches"


def run(argv: list[str], stdin: str = "", timeout: float = 120) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", SSH_ASKPASS_REQUIRE="never", LC_ALL="C.UTF-8")
    try:  # in a session of its own, so nothing can ask on a terminal
        return subprocess.run(argv, input=stdin, capture_output=True, encoding="utf-8", errors="surrogateescape",
                              timeout=timeout, env=env, start_new_session=True)
    except subprocess.TimeoutExpired:
        raise Problem(f"{argv[0]}: no answer within {timeout:.0f} s") from None
    except OSError as exc:
        raise Problem(f"{argv[0]}: {exc.strerror}") from None


def without_credentials(text: str) -> str:
    return re.sub(r"//[^/@\s]+@", "//", text)


def answer(done: subprocess.CompletedProcess, what: str) -> str:
    if done.returncode:
        lines = [line for line in done.stderr.splitlines() if line.strip() and not line.startswith("  fix: ")]
        said = (lines or ["no message"])[-1]  # credctl puts its advice below what went wrong
        raise Problem(f"{what} failed: {without_credentials(said)[:200]}")
    return done.stdout


def git(where: Path | str, *args: str, stdin: str = "", timeout: float = 120) -> str:
    done = run(["git", "-c", "gc.auto=0", "-c", "maintenance.auto=false", "-C", str(where), *args], stdin, timeout)
    return answer(done, f"git {args[0]}")


def ask(where: Path | str, *args: str) -> str:
    """For questions where a failure is an answer, given as an empty text."""
    done = run(["git", "-C", str(where), *args])
    return done.stdout.strip() if done.returncode == 0 else ""


# ---------------------------------------------------------------------------- what the server says

@dataclass
class Forge:
    ours: bool  # we administer it and it is not archived: only then its branches are ours to remove
    deletes_merged: bool
    pulls: list[dict]  # number, state (open, merged, closed), branch, base


def forgejo(slug: str) -> tuple[dict, list[dict]]:
    """The repository and all its pull requests, read with a credential of the broker's."""
    web = os.environ.get("AGENTOPS_FORGEJO_URL", ci_wake.FORGEJO_URL).rstrip("/")
    done = run(["credctl", "exec", "repo.read", "--repository", f"forgejo:{slug}", "--", "bash", "-c",
                FORGEJO_READ, "_", f"{web}/api/v1/repos/{slug}"], timeout=170)
    if done.returncode and (no := re.search(r".*(?:repository-unregistered|integration-unconfigured).*", done.stderr)):
        raise NotServed(without_credentials(no.group())[:200])
    # Not splitlines(): that also splits at characters which JSON allows in a title.
    info, *pages = [json.loads(line) for line in answer(done, "the Forgejo request").split("\n") if line.strip()]
    return info, [row for page in pages for row in page]


def ask_forge(url: str) -> Forge | None:
    """None: the address is on no forge we know."""
    kind, slug = ci_wake.forge_of(url) or ("", "")
    if kind == "github":
        info = json.loads(answer(run(["gh", "repo", "view", slug, "--json",
                                      "viewerPermission,isArchived,deleteBranchOnMerge"]), "gh repo view"))
        rows = json.loads(answer(run(["gh", "pr", "list", "-R", slug, "--state", "all", "-L", "5000", "--json",
                                      "number,state,headRefName,baseRefName"], timeout=170), "gh pr list"))
        return Forge(info["viewerPermission"] == "ADMIN" and not info["isArchived"], info["deleteBranchOnMerge"],
                     [dict(number=r["number"], state=r["state"].lower(), branch=r["headRefName"], base=r["baseRefName"])
                      for r in rows])
    if kind == "forgejo":
        info, rows = forgejo(slug)
        return Forge(info["permissions"]["admin"] and not info["archived"], info["default_delete_branch_after_merge"],
                     [dict(number=r["number"], state="merged" if r["merged"] else r["state"], branch=r["head"]["ref"],
                           base=r["base"]["ref"]) for r in rows])
    return None


@dataclass
class Server:
    main: str
    heads: dict[str, str]  # branch -> commit
    pulls: dict[int, str]  # pull request -> the head Git keeps for it, which stays put after the merge


def ask_server(repo: Path) -> Server:
    text = git(repo, "ls-remote", "--symref", "origin", "HEAD", "refs/heads/*", "refs/pull/*/head", timeout=60)
    name = re.search(r"^ref: refs/heads/(\S+)\tHEAD$", text, re.M)
    refs = dict(reversed(line.split("\t")) for line in text.splitlines() if not line.startswith("ref:"))
    aliases = set(re.findall(r"^ref: \S+\t(refs/heads/\S+)$", text, re.M))
    heads = {r.removeprefix("refs/heads/"): sha for r, sha in refs.items()
             if r.startswith("refs/heads/") and r not in aliases}
    if not name or name[1] not in heads:
        raise Problem("the server names no main branch")
    return Server(name[1], heads, {int(r.split("/")[2]): sha for r, sha in refs.items() if r.startswith("refs/pull/")})


# ------------------------------------------------------------------------------- what is in main

def present(repo: Path, commits: set[str]) -> set[str]:
    lines = git(repo, "cat-file", "--batch-check", stdin="".join(f"{c}\n" for c in sorted(commits))).splitlines()
    return {line.split()[0] for line in lines if " commit " in line}


def outside(repo: Path, main: str, commits: set[str]) -> set[str]:
    """Everything these commits lead to that main does not have."""
    if not commits:
        return set()
    return set(git(repo, "rev-list", "--stdin", stdin="".join(f"{c}\n" for c in sorted(commits)) + f"^{main}\n").split())


def proofs(repo: Path, main: str, tips: set[str], merged: dict[int, str]) -> dict[str, str]:
    """Why the work of a commit is in main, for each commit where that can be shown."""
    missing = outside(repo, main, tips)
    found = {tip: "in main" for tip in tips - missing}
    by_pull = outside(repo, main, present(repo, set(merged.values())))
    number = {sha: n for n, sha in merged.items()}
    main_tree = git(repo, "rev-parse", f"{main}^{{tree}}").strip()
    for tip in tips & missing:
        if tip in by_pull:
            found[tip] = f"merged as pull request #{number[tip]}" if tip in number else "part of a merged pull request"
            continue
        # `git cherry` is silent about merge commits, which can hold work of their own
        if not git(repo, "rev-list", "--merges", "-1", f"{main}..{tip}"):
            marks = ask(repo, "cherry", main, tip).splitlines()
            if marks and all(m.startswith("-") for m in marks):
                found[tip] = "each commit has an equal in main"
                continue
        # a conflict fails here: its tree proves nothing
        if ask(repo, "merge-tree", "--write-tree", main, tip) == main_tree:
            found[tip] = "merging it changes nothing in main"
    return found


# ----------------------------------------------------------------------------- what is in use

def in_use() -> list[str]:
    """Folders, programs and command lines of all processes, and the folders containers mount."""
    if os.readlink("/proc/self/ns/pid") != HOST_PID_NAMESPACE:
        raise Problem("running programs cannot be seen from this sandbox")
    texts = []
    for proc in Path("/proc").glob("[0-9]*"):
        for read in (lambda: os.readlink(proc / "cwd"), lambda: os.readlink(proc / "exe"),
                     lambda: os.fsdecode((proc / "cmdline").read_bytes()).replace("\0", " ")):
            try:
                texts.append(read())
            except OSError:
                pass  # it ended, or belongs to another user
    if shutil.which("docker"):
        done = run(["docker", "ps", "--no-trunc", "--format", "{{.Mounts}}"], timeout=30)
        if done.returncode and "Is the docker daemon running" not in done.stderr:
            answer(done, "docker ps")
        texts += re.split(r"[,\n]", done.stdout)
    return texts


def installed(root: Path) -> list[str]:
    """Lines of installed commands, units and settings that name a path under the dev root."""
    home = Path.home()
    config = home / ".config"
    folders = [home / ".local/bin", config / "systemd/user", Path("/etc/systemd/system"),
               home / ".local/share/uv/tools", home / ".local/share/pipx",
               *(config / p.name for p in artifacts.repos(root))]
    files = [home / ".claude/settings.json", home / ".codex/config.toml", home / ".codex/hooks.json",
             config / "opencode/opencode.json"]
    for folder in folders:
        packages = folder.name in ("tools", "pipx")  # only the files that say where a package comes from
        for where, _, found in os.walk(folder):
            files += [Path(where, n) for n in found if not packages
                      or re.search(r"\.pth$|^(direct_url\.json|uv-receipt\.toml|pyvenv\.cfg)$", n)]
    lines = []
    for file in files:
        try:
            if file.is_symlink():
                lines.append(os.path.normpath(file.parent / os.readlink(file)))
            if file.is_file() and file.stat().st_size < 300_000:
                lines += [line for line in file.read_text(errors="ignore").splitlines()
                          if f"{root}/" in line and not line.startswith("[projects.")]  # folders Codex trusts
        except OSError:
            pass
    return lines


def named(path: str, texts: list[str]) -> bool:
    """A text names this path or something in it, not merely a longer name."""
    for place in {path, os.path.realpath(path)}:
        exact = re.compile(re.escape(place) + r"(?![\w.-])")
        if any(place in text and exact.search(text) for text in texts):
            return True
    return False


@dataclass
class Around:
    """What lies outside a repository and can hold a worktree."""
    now: float
    installed: list[str]
    used: list[str] | None  # None: could not be read, so no worktree is removed


# ------------------------------------------------------------------------------ one repository

@dataclass
class Item:
    kind: str  # worktree, registration, local, server
    name: str  # branch name, or the path of a worktree
    tip: str
    why: str
    log: str  # the reflog that goes with it
    branch: str = ""  # that a worktree was on
    drops: list[str] = field(default_factory=list)  # ignored build folders that go with a worktree
    result: str = ""


@dataclass
class Tree:
    path: str
    tip: str
    branch: str  # empty when detached
    locked: bool
    admin: Path  # its folder below .git/worktrees


@dataclass
class Report:
    repo: str
    path: str
    main: str = ""
    problems: list[str] = field(default_factory=list)
    removable: list[Item] = field(default_factory=list)
    kept: Counter = field(default_factory=Counter)  # in main, but not removable now: reason -> number
    decide: list[dict] = field(default_factory=list)
    leaves_merged: bool = False  # the forge does not delete a branch after merging it
    not_served: bool = False  # the broker gives no access to its pull requests


def log_of(file: Path | str) -> tuple[float, set[str]]:
    """When a reflog was last written to, and the commits it names."""
    try:
        text = Path(file).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0, set()
    times = re.findall(r"> (\d+) [+-]\d{4}(?:\t|$)", text, re.M)
    return float(times[-1]) if times else 0, {c for pair in re.findall(r"^([0-9a-f]{40,64}) ([0-9a-f]{40,64}) ", text, re.M)
                                             for c in pair if c.strip("0")}


def trees_of(repo: Path) -> list[Tree]:
    """All registered worktrees except the main checkout."""
    # Git's list does not say which folder below .git/worktrees belongs to which path
    admins = {os.path.normpath(file.parent / file.read_text().strip()).removesuffix("/.git"): file.parent
              for file in (repo / ".git/worktrees").glob("*/gitdir")}
    found = []
    for block in git(repo, "worktree", "list", "--porcelain", "-z").split("\0\0")[1:]:
        d = dict(line.partition(" ")[::2] for line in block.split("\0") if line)
        if path := d.get("worktree"):
            if path not in admins:
                raise Problem(f"the registration of {path} could not be read")
            found.append(Tree(path, d.get("HEAD", ""), d.get("branch", "").removeprefix("refs/heads/"),
                              "locked" in d, admins[path]))
    return found


def checked_out(repo: Path, trees: list[Tree]) -> set[str]:
    """Also the branches an unfinished rebase will write to: Git lists their worktrees as detached."""
    return {ask(repo, "symbolic-ref", "-q", "--short", "HEAD"), *(t.branch for t in trees),
            *(file.read_text().strip().removeprefix("refs/heads/") for at in (".git", ".git/worktrees/*")
              for file in repo.glob(f"{at}/rebase-*/head-name"))}


def loose_files(path: Path | str) -> tuple[list[str], list[str]]:
    """Uncommitted files, and all ignored files and folders."""
    changed, ignored = [], []
    for record in filter(None, git(path, "status", "--porcelain", "-z", "--no-renames", "--untracked-files=all",
                                   "--ignored=matching").split("\0")):
        (ignored if record.startswith("!!") else changed).append(record[3:])
    # changes that Git was told not to report
    for line in filter(None, git(path, "ls-files", "-v", "-z").split("\0")):
        if line[0].islower() or line[0] == "S" and os.path.lexists(os.path.join(path, line[2:])):
            changed.append(line[2:])
    return changed, ignored


def cannot_be_rebuilt(path: str, ignored: list[str]) -> list[str]:
    """The ignored files and folders that are not merely a cache or build output."""
    def holds_repository(folder: str) -> bool:
        return any(".git" in dirs + files or "HEAD" in files and {"objects", "refs"} <= set(dirs)
                   for _, dirs, files in os.walk(os.path.join(path, folder)))

    def in_ignored_folder(entry: str) -> bool:
        # .artifacts/build/ is no build output when .artifacts/* is ignored: any other name there is ignored too
        parents = [str(p) for p in Path(entry).parents if str(p) != "."]
        done = run(["git", "-C", path, "check-ignore", "--no-index", "-z", "--stdin"],
                   "".join(f"{p}/agentops-probe\0" for p in parents)) if parents else None
        if done and done.returncode > 1:
            answer(done, "git check-ignore")
        return bool(done and done.stdout)

    return [f for f in ignored if not CACHES.search(f) and (not BUILDS.search(f) or in_ignored_folder(f))
            or f.endswith("/") and holds_repository(f)]


def newest(path: Path | str, files: list[str]) -> float:
    times = [0.0]
    for file in files:
        try:
            times.append(os.lstat(os.path.join(path, file)).st_mtime)
        except OSError:
            pass  # deleted
    return max(times)


def changed_since(path: str, since: float) -> bool:
    def fail(exc: OSError) -> None:
        raise exc
    for where, dirs, files in os.walk(path, onerror=fail):
        caches = [d for d in dirs if CACHES.search(d)]  # large; its own time is enough
        builds = [d for d in dirs if BUILDS.search(d + "/")]
        dirs[:] = [d for d in dirs if d not in caches]
        if any(os.lstat(os.path.join(where, name)).st_mtime > since for name in files + caches + builds):
            return True
    return False


def held(tree: Tree, around: Around) -> str | None:
    """Why a worktree whose work is in main must stay for now, apart from files in it."""
    since = around.now - IDLE_DAYS * DAY
    if tree.locked:
        return "locked"
    if "/_projects/" in tree.path:
        return "part of an assembled project"
    if named(tree.path, around.installed):
        return "something installed names it"
    if log_of(tree.admin / "logs/HEAD")[0] > since:
        return "changed recently"
    if any((tree.admin / name).exists() for name in UNFINISHED):
        return "unfinished rebase, merge or bisect"
    if around.used is None:  # then this may be a sandbox, where a folder can be hidden too
        return "programs could not be checked"
    if named(tree.path, around.used):
        return "in use"
    if not os.path.lexists(tree.path):
        return "its drive may not be mounted" if re.match(r"/(media|mnt|run/media)/", tree.path) else None
    if os.path.realpath(ask(tree.path, "rev-parse", "--absolute-git-dir") or "/") != os.path.realpath(tree.admin):
        return "its folder is no worktree of this repository"
    if ask(tree.path, "rev-parse", "HEAD") != tree.tip:
        return "moved"
    if (tree.admin / "modules").exists() or re.search(r"^160000 ", git(tree.path, "ls-files", "-s"), re.M):
        return "holds a submodule"  # Git refuses to remove it
    try:
        return "changed recently" if changed_since(tree.path, since) else None
    except OSError as exc:
        return f"its files could not be read ({exc.strerror})"


def files_text(changed: list[str], ignored: list[str]) -> list[str]:
    return [f"{len(files)} {what} file(s): {', '.join(files[:2])}" + (", ..." if len(files) > 2 else "")
            for what, files in (("uncommitted", changed), ("ignored", ignored)) if files]


def look(repo: Path, around: Around) -> Report:
    """Everything about one repository. Changes nothing but remote-tracking refs."""
    report, logs, now = Report(repo.name, str(repo)), repo / ".git/logs", around.now
    url, forge = ask(repo, "config", "--get", "remote.origin.url") and ask(repo, "remote", "get-url", "origin"), None
    if url:
        server = ask_server(repo)
        git(repo, "fetch", "--quiet", "--prune", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules",
            "origin", timeout=300)
        try:
            forge = ask_forge(url)
            if not forge:
                report.problems.append("origin is on no known forge: its pull requests and open branches are not judged")
        except NotServed:
            report.not_served = True
        except (Problem, ValueError, KeyError, TypeError) as exc:
            report.problems.append(f"pull requests could not be read, so open branches are not judged ({exc})")
        main = server.heads[server.main]
    else:
        name = next((n for n in ("main", "master") if ask(repo, "rev-parse", "-q", "--verify", f"refs/heads/{n}")), "")
        if not name:  # brand new, or it needs a main branch: nothing to compare with
            report.decide.append({"what": "whole repository", "where": [str(repo)], "notes": [
                "no remote and no main branch, so nothing in it was judged"],
                "days": max(0, int((now - (log_of(logs / "HEAD")[0] or (repo / ".git/HEAD").stat().st_mtime)) / DAY))})
            return report
        main, server = ask(repo, "rev-parse", f"refs/heads/{name}"), Server(name, {}, {})
    if not present(repo, {main}):
        raise Problem("main moved while it was read")
    pulls_known = bool(forge) or not url
    pulls = forge.pulls if forge else []
    report.main, report.leaves_merged = main, bool(forge and forge.ours and not forge.deletes_merged)
    open_heads = {p["branch"] for p in pulls if p["state"] == "open"}
    needed = open_heads | {p["base"] for p in pulls if p["state"] == "open"}
    closed = {p["branch"]: p["number"] for p in pulls if p["state"] == "closed"}
    merged = {p["number"]: server.pulls[p["number"]] for p in pulls
              if p["state"] == "merged" and p["base"] == server.main and p["number"] in server.pulls}

    patterns = ask(repo, "config", "--get-all", "agentops.keep").splitlines()

    def stays(name: str) -> bool:
        return name in LONG_LIVED or any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns)

    local, aimed_at = {}, set()  # a symbolic ref is another name for a branch, and no branch of its own
    for line in git(repo, "for-each-ref", "--format=%(objectname) %(refname:lstrip=2) %(symref:lstrip=2)",
                    "refs/heads").splitlines():
        sha, name, target = line.split(" ")
        if target:
            aimed_at.add(target)
        else:
            local[name] = sha
    trees = trees_of(repo)
    tips = present(repo, {*local.values(), *server.heads.values(), *(t.tip for t in trees)})
    proof = proofs(repo, main, tips, merged)
    made = {sha: float(when) for sha, when in (line.split() for line in git(
        repo, "log", "--no-walk=unsorted", "--stdin", "--format=%H %ct", stdin="".join(f"{t}\n" for t in [main, *tips])
    ).splitlines())}

    # One entry for each piece of work, however many places hold it
    decide: dict[str, dict] = {}

    def undecided(what: str, where: str, when: float, notes: list[str], always: bool = False, tip: str = "") -> None:
        entry = decide.setdefault(what, {"what": what, "when": 0.0, "notes": [], "where": [], "always": False,
                                         "tips": set()})
        entry["tips"] |= {tip} & tips
        entry["when"], entry["always"] = max(entry["when"], when), entry["always"] or always
        entry["where"].append(where)
        entry["notes"] += [n for n in notes if n not in entry["notes"]]

    current = ask(repo, "symbolic-ref", "-q", "--short", "HEAD")
    inside = {os.path.relpath(t.path, repo) + "/" for t in trees}  # these are judged below
    changed = [f for f in loose_files(repo)[0] if f not in inside and not TOOL_STATE.search(f)]
    notes = [] if current == server.main else [f"it is on {current or 'no branch'}"]
    if notes := notes + files_text(changed, []):
        undecided("main checkout", str(repo), newest(repo, changed) or log_of(logs / "HEAD")[0], notes, always=True)
    for line in ask(repo, "stash", "list", "--format=%h %ct %gs").splitlines():
        sha, when, subject = line.split(" ", 2)
        undecided(f"stash {sha}", "stash", float(when), [subject[:80]], always=True)

    leaving = set()  # paths of the worktrees that can go
    by_tip = {tip: name for name, tip in [*server.heads.items(), *local.items()]}
    for tree in trees:
        if stays(tree.path) or stays(tree.branch):
            continue
        done, exists, log = tree.tip in proof, os.path.lexists(tree.path), str(tree.admin / "logs/HEAD")
        what, when = tree.branch or by_tip.get(tree.tip, tree.path), max(made.get(tree.tip, 0), log_of(log)[0])
        reason = held(tree, around) if done or not exists else None
        if reason:
            report.kept[reason] += 1
        elif not exists and (done or tree.branch):  # the branch keeps its commits
            report.removable.append(Item("registration", tree.path, tree.tip, "its folder is gone", log, branch=tree.branch))
            leaving.add(tree.path)
        else:
            try:
                changed, ignored = loose_files(tree.path) if exists else ([], [])
                kept_files = cannot_be_rebuilt(tree.path, ignored) if done else []
            except Problem as exc:
                report.problems.append(f"{tree.path}: {exc}")
                continue
            when = max(when, newest(tree.path, changed))
            if done and not changed and not kept_files:
                report.removable.append(Item("worktree", tree.path, tree.tip, proof[tree.tip], log,
                                             branch=tree.branch, drops=[f for f in ignored if BUILDS.search(f)]))
                leaving.add(tree.path)
            elif done:
                undecided(what, tree.path, when, ["finished, but holds " + " and ".join(files_text(changed, kept_files))],
                          always=when < now - IDLE_DAYS * DAY)
            elif changed or pulls_known and what not in open_heads:
                undecided(what, tree.path, when, files_text(changed, []), tip=tree.tip)

    busy = checked_out(repo, [t for t in trees if t.path not in leaving])
    refs = [("local", name, tip, logs / "refs/heads" / name) for name, tip in local.items()]
    if forge and forge.ours and ask(repo, "remote", "get-url", "--push", "--all", "origin") == url:
        refs += [("server", name, tip, logs / "refs/remotes/origin" / name) for name, tip in server.heads.items()]
    for kind, name, tip, log in refs:
        if name == server.main:
            if tip in tips and tip not in proof:
                undecided(name, kind, made[tip], [], always=made[tip] < now - IDLE_DAYS * DAY, tip=tip)
        elif tip not in tips or stays(name):
            continue
        elif tip not in proof:
            if pulls_known and name not in open_heads:
                undecided(name, kind, made[tip], [f"pull request #{closed[name]} was closed without merging"]
                          if name in closed else [], tip=tip)
        elif not pulls_known:
            report.kept["its pull requests could not be read"] += 1
        elif name in needed:
            report.kept["an open pull request needs it"] += 1
        elif kind == "local" and name in busy:
            report.kept["checked out"] += 1
        elif kind == "local" and name in aimed_at:
            report.kept["a symbolic ref names it"] += 1
        elif max(made[tip], log_of(log)[0]) > now - IDLE_DAYS * DAY:
            report.kept["changed recently"] += 1
        else:
            report.removable.append(Item(kind, name, tip, proof[tip], str(log)))

    for entry in sorted(decide.values(), key=lambda e: e["when"]):
        if entry["always"] or entry["when"] < now - DECIDE_DAYS * DAY:
            open_work = [f"{len(outside(repo, main, entry['tips']))} commit(s) not in main"] if entry["tips"] else []
            report.decide.append({"what": entry["what"], "days": max(0, int((now - entry["when"]) / DAY)),
                                  "notes": open_work + entry["notes"], "where": entry["where"]})
    return report


# ------------------------------------------------------------------------------------ removing

def restore_lines(report: Report, bundle: str) -> str:
    """A command for each item. Worktrees come after the branches they were on."""
    def line(*words: str) -> str:
        return shlex.join(["git", "-C", report.path, *words])
    lines = ["# Puts back what `agentops branches --apply` removed. A worktree line needs its branch to exist."]
    if bundle:
        lines += ["# First the commits that main does not have:", line("fetch", bundle, "refs/safety/*:refs/safety/*")]
    lines += [line("branch", i.name, i.tip) for i in report.removable if i.kind == "local"]
    lines += [line("worktree", "add", i.name, i.branch) if i.branch else line("worktree", "add", "--detach", i.name, i.tip)
              for i in report.removable if i.kind in ("worktree", "registration")]
    lines += [line("push", "origin", f"{i.tip}:refs/heads/{i.name}") for i in report.removable if i.kind == "server"]
    return "\n".join(lines) + "\n"


def save(report: Report, folder: Path) -> None:
    """The commits of the removable items, and of their reflogs, that main does not have. Verified."""
    repo = Path(report.path)
    folder.mkdir(parents=True, mode=0o700)
    tips = {i.tip for i in report.removable if i.tip.strip("0")}
    there = present(repo, tips.union(*(log_of(i.log)[1] for i in report.removable)))
    if tips - there:
        raise Problem("nothing removed: a commit to be saved is not there")
    wanted = sorted(there & outside(repo, report.main, there))
    bundle, refs = str(folder / "commits.bundle"), [f"refs/safety/{sha}" for sha in wanted]
    (folder / "restore.sh").write_text(restore_lines(report, bundle if wanted else ""), encoding="utf-8",
                                       errors="surrogateescape")
    if not wanted:
        return
    git(repo, "update-ref", "--stdin", stdin="".join(f"update {r} {sha}\n" for r, sha in zip(refs, wanted)))
    try:
        git(repo, "bundle", "create", "--quiet", bundle, "--stdin", stdin="\n".join([*refs, f"^{report.main}"]) + "\n",
            timeout=600)
        git(repo, "bundle", "verify", "--quiet", bundle)
        if {line.split()[0] for line in git(repo, "bundle", "list-heads", bundle).splitlines()} != set(wanted):
            raise Problem("nothing removed: the safety copy does not hold every commit")
    finally:
        git(repo, "update-ref", "--stdin", stdin="".join(f"delete {r}\n" for r in refs))


def remove(report: Report, around: Around) -> None:
    """Every item is checked again right before it goes. Worktrees go without force."""
    repo = Path(report.path)
    trees = {t.path: t for t in trees_of(repo)}
    for item in (i for i in report.removable if i.kind in ("worktree", "registration")):
        tree = trees.get(item.name)
        try:
            if not tree or tree.tip != item.tip or os.path.lexists(item.name) != (item.kind == "worktree"):
                reason = "moved"
            else:
                reason = held(tree, around)
                if not reason and item.kind == "worktree":
                    changed, ignored = loose_files(item.name)
                    if changed or cannot_be_rebuilt(item.name, ignored):
                        reason = "it has new files"
            if not reason:
                git(repo, "worktree", "remove", item.name, timeout=300)
            item.result = f"kept: {reason}" if reason else "removed"
        except Problem as exc:
            item.result = f"failed: {exc}"
    busy = checked_out(repo, trees_of(repo))
    for item in (i for i in report.removable if i.kind == "local"):
        if item.name in busy:
            item.result = "kept: checked out"
            continue
        try:  # Git deletes it only if it is still at this commit
            git(repo, "update-ref", "--no-deref", "-d", f"refs/heads/{item.name}", item.tip)
            ask(repo, "config", "--remove-section", f"branch.{item.name}")
            item.result = "removed"
        except Problem as exc:
            moved = ask(repo, "rev-parse", "-q", "--verify", f"refs/heads/{item.name}") != item.tip
            item.result = "kept: moved" if moved else f"failed: {exc}"
    far = [i for i in report.removable if i.kind == "server"]
    for part in (far[n:n + 25] for n in range(0, len(far), 25)):
        push = run(["git", "-C", str(repo), "push", "--no-verify", "origin",
                    *(f"--force-with-lease=refs/heads/{i.name}:{i.tip}" for i in part),
                    *(f":refs/heads/{i.name}" for i in part)], timeout=300)
        heads = ask_server(repo).heads
        for item in part:
            now_at = heads.get(item.name)
            item.result = "removed" if not now_at else "kept: moved" if now_at != item.tip else \
                "failed: " + " ".join(without_credentials(push.stderr).split())[-200:]


def drop_old_copies(folder: Path, now: float) -> None:
    copies = sorted((p for p in folder.iterdir() if re.fullmatch(r"\d{8}T\d{6}Z", p.name)), reverse=True)
    for old in copies[KEEP_COPIES:]:
        if old.stat().st_mtime < now - KEEP_COPY_DAYS * DAY:
            shutil.rmtree(old)


# ----------------------------------------------------------------------------------- the report

def survey(repos: list[Path], root: Path, safe: Path | None) -> dict:
    """All repositories; with `safe` also the safety copy and the removal, one repository after its report."""
    now, problems, used = time.time(), [], None
    try:
        used = in_use()
    except (Problem, OSError) as exc:
        problems.append(f"no worktree can be removed: {exc}")
    around = Around(now, installed(root), used)

    def one(repo: Path) -> Report:
        report = Report(repo.name, str(repo))
        try:
            report = look(repo, around)
            if safe and report.removable:
                save(report, safe / repo.name)
                remove(report, Around(time.time(), around.installed, None if used is None else in_use()))
        except Exception as exc:  # noqa: BLE001 - one broken repository must not stop the others
            report.problems.append(str(exc) if isinstance(exc, Problem) else f"{type(exc).__name__}: {exc}")
        return report

    with ThreadPoolExecutor(8) as pool:
        reports = list(pool.map(one, repos))
    return {"schema": SCHEMA, "at": now, "applied": safe is not None,
            "safety_copy": str(safe) if safe and safe.exists() else None, "problems": problems,
            "repositories": [{**vars(r), "removable": [vars(i) for i in r.removable]} for r in reports]}


def failed(doc: dict) -> bool:
    return bool(doc["problems"] or any(r["problems"] or any(i["result"].startswith("failed") for i in r["removable"])
                                       for r in doc["repositories"]))


def render(doc: dict) -> str:
    repos = doc["repositories"]
    items = [(r["repo"], i) for r in repos for i in r["removable"]]
    broken = [("all", p) for p in doc["problems"]] + [(r["repo"], p) for r in repos for p in r["problems"]]
    unread = sum(bool(r["problems"]) for r in repos)
    words = {"worktree": "worktrees", "registration": "registrations without a folder", "local": "local branches",
             "server": "branches on the server"}

    def count(rows: list[dict]) -> str:
        kinds = Counter(i["kind"] for i in rows)
        return ", ".join(f"{kinds[k]} {text}" for k, text in words.items() if kinds[k]) or "none"

    lines = [f"{len(repos)} repositories" + (f", {unread} NOT READ IN FULL (see below)" if unread else "")]
    if doc["applied"]:
        lines.append("Removed: " + count([i for _, i in items if i["result"] == "removed"]))
        lines += [f"  {repo}  {i['name']}  {i['result'] or 'not removed'}" for repo, i in items if i["result"] != "removed"]
        if doc["safety_copy"]:
            lines.append(f"Safety copy: {doc['safety_copy']} (way back: restore.sh in the folder of each repository)")
    else:
        lines.append("Removable: " + count([i for _, i in items]))
        lines += [f"  {r['repo']}  {count(r['removable'])}" for r in repos if r["removable"]]
    if builds := [f"{i['name']}: {', '.join(i['drops'])}" for _, i in items
                  if i["drops"] and i["result"] in ("", "removed")]:
        lines += ["Ignored build folders that go with these worktrees, without a copy:", *(f"  {b}" for b in builds)]
    kept = sum((Counter(r["kept"]) for r in repos), Counter())
    if kept:
        lines.append(f"In main, but kept for now: {kept.total()} ("
                     + ", ".join(f"{text} {n}" for text, n in kept.most_common()) + ")")
    if broken:
        lines += ["", "COULD NOT BE READ OR DONE", *(f"  {repo}  {text}" for repo, text in broken)]
    if closed := [r["repo"] for r in repos if r.get("not_served")]:
        lines += ["", "THE BROKER DOES NOT SERVE THESE (pull requests not read, open branches not judged)",
                  "  " + ", ".join(closed)]
    if leaves := [r["repo"] for r in repos if r["leaves_merged"]]:
        lines += ["", "THE FORGE KEEPS MERGED BRANCHES (switch on deletion after merging)", "  " + ", ".join(leaves)]
    lines += ["", f"NEEDS A DECISION (land it, finish it or drop it): {sum(len(r['decide']) for r in repos)}"]
    for r in repos:
        lines += [f"  {r['repo']}"] if r["decide"] else []
        for e in r["decide"]:
            where = [w for w in e["where"] if w not in (e["what"], "stash", r["path"])]
            lines.append(f"    {e['what']}  {e['days']} d  {'; '.join(e['notes'])}" + (f"  [{', '.join(where)}]" if where else ""))
    return "\n".join("".join(c if c.isprintable() else "?" for c in line) for line in lines)


def last_report() -> dict | None:
    try:
        doc = json.loads((state_dir() / "last.json").read_text(encoding="utf-8"))
        return doc if doc.get("schema") == SCHEMA else None
    except (OSError, ValueError):
        return None


def main(argv: list[str] | None = None) -> int:
    about, _, more = __doc__.partition("\n\n")
    p = argparse.ArgumentParser(prog="agentops branches", description=about, epilog=more,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("timer", nargs="*", metavar="timer install|remove|status", help="the weekly run")
    p.add_argument("--apply", action="store_true", help="remove what is removable, after a safety copy")
    p.add_argument("--last", action="store_true", help="show the saved report instead of looking")
    p.add_argument("--repo", action="append", metavar="NAME", help="only this repository (repeatable)")
    p.add_argument("--root", type=Path, default=artifacts.default_root().parent, help="default: %(default)s")
    p.add_argument("--json", action="store_true", help=f"the whole report ({SCHEMA})")
    args = p.parse_args(argv)
    if args.timer:
        if len(args.timer) != 2 or args.timer[0] != "timer" or args.timer[1] not in ("install", "remove", "status"):
            p.error("expected: timer install, timer remove or timer status")
        try:
            print("\n".join(TIMER.act(args.timer[1], Path(__file__).resolve().parents[1] / "bin" / "agentops")))
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"agentops branches: {exc}", file=sys.stderr)
            return 1
        return 0
    if args.apply and args.last:
        p.error("--apply looks for itself; it does not go with --last")

    note = ""
    if args.last:
        doc = last_report()
        if not doc:
            print("agentops branches: no saved report yet; run `agentops branches`", file=sys.stderr)
            return 1
        days = (time.time() - doc["at"]) / DAY
        note = f"Report from {days:.0f} day(s) ago" + (
            "; the weekly run is overdue (agentops branches timer status)" if days > 9 else "") + "\n"
        known = {r["repo"] for r in doc["repositories"]}
    else:
        found = artifacts.repos(args.root)
        known = {r.name for r in found}
    if not known:
        p.error(f"no repositories under {args.root}")
    if unknown := sorted(set(args.repo or []) - known):
        p.error(f"no repository {', '.join(unknown)}")
    if args.last:
        doc["repositories"] = [r for r in doc["repositories"] if not args.repo or r["repo"] in args.repo]
    else:
        safety = state_dir() / "safety"
        safety.mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(state_dir() / "lock", "w") as lock:
            if args.apply:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    print("agentops branches: another run is removing right now", file=sys.stderr)
                    return 1
            safe = safety / time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) if args.apply else None
            doc = survey([r for r in found if not args.repo or r.name in args.repo], args.root, safe)
            if doc["safety_copy"]:
                drop_old_copies(safety, time.time())
        if not args.repo:
            artifacts.atomic_write(state_dir() / "last.json", json.dumps(doc, indent=1) + "\n")
    print(json.dumps(doc, indent=2) if args.json else note + render(doc))
    return 1 if failed(doc) else 0


if __name__ == "__main__":
    raise SystemExit(main())
