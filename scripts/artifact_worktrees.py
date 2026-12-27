"""Which registered worktrees are finished: the checks behind `agentops artifacts report --worktrees`
and `agentops artifacts retire --worktrees LIST`.

Not a command of its own. `Survey.scan` sorts every registered worktree into removable, keep
(with reasons) and unknown; `Survey.remove` runs all checks again and then `git worktree remove`,
without force and without a second attempt. A check that fails or cannot see enough adds an
`unknown` reason, and a worktree with any reason stays.

`git worktree remove` refuses changed and untracked files but deletes ignored ones, so ignored
files are judged here: only what `cache_problem` recognises may go with the worktree.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

IDLE_DAYS = 7
NETWORK_SECONDS = 45
GIT_SECONDS = 300
# The inode of the first PID namespace (PROC_PID_INIT_INO): in any other one, /proc hides
# the host's processes.
HOST_PID_NAMESPACE = "pid:[4026531836]"

# ---- reviewed list of what a removal may delete -------------------------------------------
# Tool caches, by directory name; contents are still searched for protected files.
CACHES = {"__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache"}
# Installed packages: they ship certificates, logs and databases of their own, so only their
# top level is searched for protected files (and every level for Git repositories).
PACKAGES = {".venv", "node_modules", ".direnv"}
# Build output counts only beside the project file that rebuilds it.
BUILD_OUTPUT = {"obj": ("*.csproj", "*.fsproj"), "bin": ("*.csproj", "*.fsproj"),
                ".next": ("package.json",), ".astro": ("package.json",), ".godot": ("project.godot",)}
EGG_INFO = {"PKG-INFO", "SOURCES.txt", "dependency_links.txt", "entry_points.txt", "requires.txt",
            "top_level.txt", "not-zip-safe", "zip-safe", "namespace_packages.txt"}
# Never deleted, also inside an allowed cache.
PROTECTED = re.compile(
    r"^\.env(rc|\..*)?$|\.env$|^id_(rsa|dsa|ecdsa|ed25519)|^(credentials?|secrets?|tokens?|kubeconfig|"
    r"talosconfig)([_-][\w-]*)?(\.(json|ya?ml|toml|txt|ini|cfg|conf))?$|\.(db|sqlite3?|db3)(-wal|-shm|-journal)?$|"
    r"\.(key|pem|p12|pfx|kdbx|age|gpg|asc|log|jsonl|ndjson|dump|sql|bak)$", re.I)
# mypy names its files after modules (`secrets.data.json`) or keeps them in one database.
MYPY_FILE = re.compile(r"\.(data|meta)\.json$|^cache(\.\d+)?\.db(-wal|-shm|-journal)?$")

# What Git (and the Claude clients) keep per worktree in .git/worktrees/<name>. Anything else
# there is an unfinished merge, rebase or bisect, or data that exists nowhere else.
ADMIN_FILES = {"gitdir", "commondir", "refs", "logs", "HEAD", "index", "ORIG_HEAD", "COMMIT_EDITMSG",
               "FETCH_HEAD", "AUTO_MERGE", "REBASE_HEAD", "config.worktree", "locked", "info",
               "CLAUDE_BASE", "claude-desktop-worktree"}
ADMIN_CONFIG = {"core.hookspath", "core.untrackedcache", "core.sparsecheckout", "core.sparsecheckoutcone",
                "index.sparse"}
# Session daemons that refuse inspection by design and do not work in project folders.
SESSION_DAEMONS = {"systemd", "(sd-pam)", "ssh-agent", "gpg-agent", "fusermount3", "greetd"}
SHA = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")


@dataclass
class Row:
    repo: str
    repo_path: str
    path: str
    head: str | None = None
    branch: str | None = None  # None: detached
    drops: list[str] = field(default_factory=list)  # ignored caches a removal deletes
    keep: list[dict] = field(default_factory=list)
    unknown: list[dict] = field(default_factory=list)
    size_bytes: int | None = None

    def stay(self, code: str, text: str) -> None:
        self.keep.append({"code": code, "text": text})

    def unsure(self, code: str, text: str) -> None:
        self.unknown.append({"code": code, "text": text})

    @property
    def state(self) -> str:
        return "keep" if self.keep else "unknown" if self.unknown else "removable"

    def confirmed(self) -> dict:
        """What a confirmation covers: a difference in any of these keeps the worktree."""
        return {k: getattr(self, k) for k in ("repo", "repo_path", "path", "head", "branch", "drops")}

    def recreate(self) -> list[str]:
        base = ["git", "-C", self.repo_path, "worktree", "add"]
        return [*base, self.path, self.branch] if self.branch else [*base, "--detach", self.path, self.head or ""]


def list_id(rows: Iterable[dict], idle_days: float) -> str:
    """The id a removal must repeat: it changes with any row, or with the idle time."""
    text = json.dumps({"idle_days": idle_days, "rows": sorted(rows, key=lambda r: r["path"])}, sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def execute(argv: list[str], timeout: float = GIT_SECONDS, stdin: str = "") -> tuple[int, str, str]:
    """Exit status, stdout, stderr. Its own session, killed as a whole on timeout: no prompt can
    reach a terminal, and an ssh child does not outlive the limit. 124 on timeout, 127 not started."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") or k.startswith("GIT_SSH")
           or k.startswith("GIT_CONFIG")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GIT_NO_REPLACE_OBJECTS="1", LC_ALL="C")
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                env=env, start_new_session=True)
    except OSError as exc:
        return 127, "", str(exc)
    try:
        out, err = proc.communicate(os.fsencode(stdin), timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate()
        return 124, "", f"no answer within {timeout:.0f} s"
    except BaseException:
        os.killpg(proc.pid, signal.SIGKILL)
        raise
    return proc.returncode, os.fsdecode(out), os.fsdecode(err)


def git(where: str | Path, *args: str, timeout: float = GIT_SECONDS, stdin: str = "") -> tuple[int, str, str]:
    # A stale file monitor or untracked cache must not answer for the file system.
    return execute(["git", "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false", "-C", str(where),
                    *args], timeout, stdin)


def last_line(text: str) -> str:
    return (text.strip().splitlines() or ["no message"])[-1][:200]


def inside(path: str, folder: str) -> bool:
    return path == folder or path.startswith(folder.rstrip("/") + "/")


# ------------------------------------------------------------- the server's main branch

@dataclass
class Main:
    name: str = ""
    sha: str = ""
    error: str = ""


def server_main(repo: Path, timeout: float = NETWORK_SECONDS) -> Main:
    """The default branch on the server as it is now. Missing commits are fetched, but no ref,
    FETCH_HEAD or checkout changes."""
    code, out, _ = git(repo, "remote")
    remotes = out.split()
    remote = "origin" if "origin" in remotes else remotes[0] if len(remotes) == 1 else None
    if code or not remote:
        return Main(error="no remote named origin")
    code, out, err = git(repo, "ls-remote", "--symref", remote, "HEAD", timeout=timeout)
    ref = re.search(r"^ref: refs/heads/(\S+)\tHEAD$", out, re.M)
    sha = re.search(r"^([0-9a-f]{40,64})\tHEAD$", out, re.M)
    if code or not ref or not sha:
        return Main(error=f"the server could not be read ({last_line(err) if code else 'no main branch'})")
    main = Main(name=ref.group(1), sha=sha.group(1))
    if git(repo, "cat-file", "-e", main.sha + "^{commit}")[0]:
        code, _, err = git(repo, "-c", "gc.auto=0", "-c", "maintenance.auto=false", "fetch", "--quiet",
                           "--no-tags", "--no-prune", "--no-write-fetch-head", "--no-recurse-submodules",
                           "--refmap=", remote, f"refs/heads/{main.name}", timeout=timeout * 4)
        if code or git(repo, "cat-file", "-e", main.sha + "^{commit}")[0]:
            return Main(error=f"main could not be fetched ({last_line(err) if code else 'it moved'})")
    return main


def merged_pulls(repo: Path) -> dict[str, list[tuple[int, str]]]:
    """branch -> [(number, head commit)] of merged pull requests; raises when they cannot be read."""
    import ci_wake  # the forge readers, with their credential routes
    code, url, _ = git(repo, "remote", "get-url", "origin")
    forge = None if code else ci_wake.forge_of(url.strip())
    if not forge:
        raise ci_wake.ReadError("origin is on no known forge")
    reader = ci_wake.guard_forge(*forge, time.monotonic() + 120)
    size = 100 if forge[0] == "github" else 50
    found: dict[str, list[tuple[int, str]]] = {}
    for page in range(1, 41):
        rows = reader.read(f"pulls?state=closed&page={page}&{'per_page' if size == 100 else 'limit'}={size}")
        for pull in rows:
            head = pull.get("head") or {}
            if pull.get("merged_at"):
                found.setdefault(str(head.get("ref")), []).append((pull["number"], str(head.get("sha"))))
        if len(rows) < size:
            break
    return found


# ------------------------------------------------------------------ use of a worktree

@dataclass
class Uses:
    """Folders in use now, or recently by an agent session: [(real path, who)]."""
    places: list[tuple[str, str]] = field(default_factory=list)
    commands: list[tuple[str, str]] = field(default_factory=list)  # (command line, who)
    mounted: list[str] = field(default_factory=list)  # host folders containers can work in
    unknown: list[str] = field(default_factory=list)


def container_mounts() -> list[str]:
    """Host folders the running containers mount; raises when Docker does not say."""
    code, out, err = execute(["docker", "ps", "-q", "--no-trunc"], 30)
    if code:
        raise OSError(last_line(err))
    if not out.split():
        return []
    code, out, err = execute(["docker", "inspect", "--format", "{{json .Mounts}}", *out.split()], 30)
    if code:
        raise OSError(last_line(err))
    return [m["Source"] for line in out.splitlines() if line.strip()
            for m in json.loads(line) or [] if m.get("Source")]


def process_uses(proc: Path = Path("/proc"), mounts: Callable[[], list[str]] = container_mounts) -> Uses:
    """Working folder, program, open files and command line of every process.

    Other users' processes hide the first three. Kernel threads, system services and a few
    session daemons are taken as not working in a worktree unless their command line names it;
    for containers Docker's mounts are asked; any other hidden process makes the answer unknown."""
    uses = Uses()
    try:
        if os.readlink(proc / "self/ns/pid") != HOST_PID_NAMESPACE:
            uses.unknown.append("this process cannot see the host's processes (PID namespace)")
        pids = [name for name in os.listdir(proc) if name.isdigit()]
    except OSError as exc:
        uses.unknown.append(f"processes cannot be read ({exc.strerror})")
        return uses
    containers = False
    for pid in pids:
        base = proc / pid
        try:
            name = (base / "comm").read_text(errors="replace").strip()
            command = (base / "cmdline").read_bytes()
            who = f"process {pid} ({name})"
            if command:
                uses.commands.append((os.fsdecode(command).replace("\0", " "), who))
            try:
                for link in [base / "cwd", base / "exe", base / "root", *(base / "fd").iterdir()]:
                    try:
                        uses.places.append((os.readlink(link).removesuffix(" (deleted)"), who))
                    except FileNotFoundError:
                        pass
            except PermissionError:
                group = (base / "cgroup").read_text().strip().rpartition(":")[2]
                if "docker" in group and group.endswith(".scope"):
                    containers = True
                elif not (not command or re.match(r"/(system\.slice/|init\.scope)", group)
                          or name in SESSION_DAEMONS):
                    uses.unknown.append(f"{who} hides its working folder")
        except (FileNotFoundError, ProcessLookupError):
            continue  # it ended meanwhile
        except OSError as exc:
            uses.unknown.append(f"process {pid} cannot be read ({exc.strerror})")
    if containers:
        try:
            uses.mounted += mounts()
        except (OSError, ValueError) as exc:
            uses.unknown.append(f"container mounts cannot be read ({exc})")
    return uses


def session_uses(since: float, proc: Path = Path("/proc")) -> Uses:
    """Agent threads active since then, as `agentops workbench` indexes them, and the folders of
    Claude Code processes that still run."""
    import workbench
    uses, coverage = Uses(), {}
    stores = workbench.Stores.from_env(os.environ)
    threads = workbench.collect(stores, since=since, hidden=True, archived=True, coverage=coverage,
                                warn=lambda message: None)
    for thread in threads:
        if thread.folder:
            uses.places.append((os.path.realpath(thread.folder), f"{thread.tool} session {thread.id[:8]}"))
    uses.unknown += [f"{tool} sessions could not be read in full" for tool in workbench.TOOLS
                     if coverage.get(tool) not in ("observed", "not-found")]
    for file in (stores.claude / "sessions").glob("*.json"):
        if (proc / file.stem).exists():
            try:
                folder = json.loads(file.read_text(encoding="utf-8")).get("cwd")
                if folder:
                    uses.places.append((os.path.realpath(folder), f"live claude session (process {file.stem})"))
            except FileNotFoundError:
                continue
            except (OSError, ValueError, AttributeError):
                uses.unknown.append(f"the live claude session of process {file.stem} could not be read")
    return uses


def mount_points() -> list[str]:
    return [re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), line.split()[4])
            for line in Path("/proc/self/mountinfo").read_text().splitlines()]


# ------------------------------------------------------------------------ ignored files

def cache_root(rel: str, extra: Iterable[str]) -> str:
    """The outermost part of an ignored path that has a cache's name, or the path itself."""
    parts = rel.rstrip("/").split("/")
    for i, part in enumerate(parts):
        if part in CACHES or part in PACKAGES or part in extra or part == "target" or part.endswith(".egg-info"):
            return "/".join(parts[:i + 1])
    return "/".join(parts)


def cache_problem(root: Path, rel: str, extra: Iterable[str] = ()) -> str | None:
    """None when `rel` is on the reviewed list and holds nothing else; otherwise why not.
    Raises OSError when it cannot be read in full."""
    path, name = root / rel, rel.rsplit("/", 1)[-1]
    link = path.is_symlink()
    if name == "result" or name.startswith("result-"):
        return None if link and os.readlink(path).startswith("/nix/store/") else "not on the reviewed list"
    if link:  # only the link goes, never what it points to
        return None if name in PACKAGES else "a link that is not on the reviewed list"
    if not path.is_dir():
        return None if name.endswith(".tsbuildinfo") else "not on the reviewed list"
    if name == ".venv" and not (path / "pyvenv.cfg").is_file():
        return "not a Python environment"
    if name == "target" and name not in extra and not (path / "CACHEDIR.TAG").is_file():
        return "not marked as a cache"
    beside = BUILD_OUTPUT.get(name)
    if beside and name not in extra and not any(any(path.parent.glob(pattern)) for pattern in beside):
        return "no project file beside it rebuilds it"
    egg = name.endswith(".egg-info")
    if not (name in CACHES or name in PACKAGES or name in extra or name == "target" or beside or egg):
        return "not on the reviewed list"

    def fail(exc: OSError) -> None:
        raise exc
    for folder, dirs, files in os.walk(path, onerror=fail):
        top = folder == str(path)
        if ".git" in dirs or (".git" in files and os.path.getsize(os.path.join(folder, ".git"))):
            return "holds a Git repository"
        for file in files:
            if name == "__pycache__" and not re.search(r"\.pyc(\.\d+)?$", file):
                return "holds a file that is not compiled Python"
            if egg and file not in EGG_INFO:
                return "holds a file that is not package metadata"
            if (top or name not in PACKAGES) and PROTECTED.search(file) \
                    and not (name == ".mypy_cache" and MYPY_FILE.search(file)):
                return f"holds a protected file ({file})"
    return None


# ------------------------------------------------------------------------------- survey

class Survey:
    def __init__(self, repos: list[Path], *, idle_days: float = IDLE_DAYS, now: float | None = None,
                 extra_caches: dict[str, list[str]] | None = None,
                 processes: Callable[[], Uses] = process_uses, sessions: Callable[[float], Uses] = session_uses,
                 pulls: Callable[[Path], dict] = merged_pulls, network_seconds: float = NETWORK_SECONDS):
        self.repos, self.idle_days, self.now = repos, idle_days, now
        self.extra = extra_caches or {}
        self.processes, self.sessions, self.pulls = processes, sessions, pulls
        self.network_seconds = network_seconds

    # .... reading
    def cutoff(self) -> float:
        return (time.time() if self.now is None else self.now) - self.idle_days * 86400

    def registered(self, repo: Path) -> tuple[list[tuple[Row, dict]], str]:
        """Every worktree Git registers for the repository except the main folder."""
        code, out, err = git(repo, "worktree", "list", "--porcelain", "-z")
        if code:
            return [], last_line(err)
        rows = []
        for block in out.split("\0\0")[1:]:
            info = dict(line.partition(" ")[::2] for line in block.split("\0") if line)
            if "worktree" in info:
                rows.append((Row(repo.name, str(repo), info["worktree"], info.get("HEAD"),
                                 info["branch"].removeprefix("refs/heads/") if "branch" in info else None), info))
        return rows, ""

    def uses(self) -> list[Uses]:
        processes = self.processes()
        if processes.unknown:  # a short-lived setuid helper hides itself too: look once more
            time.sleep(0.5)
            processes = self.processes()
        return [processes, self.sessions(self.cutoff())]

    def scan(self) -> tuple[list[Row], list[dict]]:
        """All worktrees judged, and the repositories that could not be listed. Changes nothing."""
        with ThreadPoolExecutor(8) as pool:
            listed = list(pool.map(self.registered, self.repos))
            mains = dict(zip(self.repos, pool.map(
                lambda pair: server_main(pair[0], self.network_seconds) if pair[1][0] else Main(),
                zip(self.repos, listed))))
            uses = self.uses()
            reflogs = {repo: branch_reflogs(repo) for repo, (rows, _) in zip(self.repos, listed) if rows}
            pairs = [(repo, row, info, [r.path for r, _ in rows])
                     for repo, (rows, _) in zip(self.repos, listed) for row, info in rows]
            rows = list(pool.map(lambda p: self.judge(*p, mains[p[0]], uses, reflogs[p[0]]), pairs))
            unmerged = {repo for repo, row, *_ in pairs if any(k["code"] == "unmerged" for k in row.keep)}
            pulls = dict(zip(unmerged, pool.map(self.read_pulls, unmerged)))
        for repo, row, *_ in pairs:
            for reason in row.keep:
                if reason["code"] == "unmerged":
                    self.name_pull(row, reason, pulls[repo])
        return rows, [{"repo": repo.name, "error": err} for repo, (_, err) in zip(self.repos, listed) if err]

    def read_pulls(self, repo: Path) -> dict | None:
        try:
            return self.pulls(repo)
        except Exception:  # noqa: BLE001 - only a hint: the worktree is kept either way
            return None

    @staticmethod
    def name_pull(row: Row, reason: dict, pulls: dict | None) -> None:
        if pulls is None:
            reason["text"] += "; pull requests could not be read"
            return
        same = [n for found in pulls.values() for n, sha in found if sha == row.head]
        if same:
            reason.update(code="probably-merged", pull=same[0],
                          text=f"probably merged as pull request #{same[0]}, but its commit is not in main")
        elif pulls.get(row.branch or ""):
            number = pulls[row.branch][0][0]
            reason["text"] += f"; pull request #{number} merged this branch at another commit"

    def judge(self, repo: Path, row: Row, info: dict, siblings: list[str], main: Main, uses: list[Uses],
              reflog: set[str]) -> Row:
        """Every check, cheap ones first and the file status last, right before a removal."""
        try:
            self._judge(repo, row, info, siblings, main, uses, reflog)
        except (OSError, ValueError) as exc:
            row.unsure("unreadable", f"could not be read in full ({getattr(exc, 'strerror', None) or exc})")
        return row

    def _judge(self, repo, row, info, siblings, main, uses, reflog) -> None:
        path = Path(row.path)
        if "locked" in info:
            row.stay("locked", "locked" + (f": {info['locked']}" if info["locked"] else ""))
        if not path.is_dir():
            row.stay("folder-missing", "its folder is missing, only the registration is left")
            return
        real = os.path.realpath(path)
        code, out, err = git(path, "rev-parse", "--path-format=absolute", "--show-toplevel", "--git-dir",
                             "--git-common-dir")
        found = [os.path.realpath(line) for line in out.splitlines()]
        common = os.path.realpath(repo / ".git")
        if code or len(found) != 3 or found[0] != real or found[2] != common \
                or os.path.dirname(found[1]) != os.path.join(common, "worktrees"):
            row.unsure("not-its-folder", "the folder does not answer as this repository's worktree")
            return
        admin = Path(found[1])

        if any(inside(os.path.realpath(p), real) for p in (os.getcwd(), __file__)):
            row.stay("in-use", "this command runs from it")
        for use in uses:
            who = next((who for place, who in use.places if inside(place, real)), None) \
                or next((who for text, who in use.commands if names(text, row.path) or names(text, real)), None)
            if who:
                row.stay("in-use", f"used by {who}")
            if any(inside(place, real) for place in use.mounted):
                row.stay("in-use", "a container mounts it")
            elif any(inside(real, place) for place in use.mounted):
                row.unsure("use-unknown", "a container mounts a folder above it")
            for text in use.unknown[:1]:
                row.unsure("use-unknown", text)
        if any(inside(point, real) for point in mount_points()):
            row.stay("in-use", "something is mounted inside it")
        if any(p != row.path and inside(os.path.realpath(p), real) for p in siblings):
            row.stay("nested-worktree", "another worktree lies inside it")

        self.check_admin(row, repo, admin, main, reflog)
        self.check_merged(row, repo, main)
        code, out, err = git(path, "ls-files", "-s", "-v", "-z")
        if code:
            row.unsure("unreadable", f"its index could not be read ({last_line(err)})")
        for line in filter(None, out.split("\0")):
            tag, mode, file = line[0], line[2:8], line.partition("\t")[2]
            if mode == "160000":
                row.stay("submodule", f"holds a submodule ({file})")
                break
            if tag.islower() or (tag == "S" and os.path.lexists(path / file)):
                row.stay("hidden-changes", f"Git is told not to report changes to {file}")
                break
        # Reading every file's time is the slow part: skip it when the worktree stays anyway.
        used = newest_admin(admin) if row.keep else max(newest_admin(admin), newest_file(path))
        if used > self.cutoff():
            days = max(0.0, (self.cutoff() + self.idle_days * 86400 - used) / 86400)
            row.stay("recently-used", f"last used {days:.0f} day(s) ago")
        self.check_files(row, path)

    def check_admin(self, row: Row, repo: Path, admin: Path, main: Main, reflog: set[str]) -> None:
        entries = {p.name for p in admin.iterdir()}
        if entries & {"index.lock", "HEAD.lock"}:
            row.stay("locked", "a Git command holds or left a lock")
        elif "modules" in entries:
            row.stay("submodule", "holds a submodule's repository")
        else:
            odd = sorted(e for e in entries - ADMIN_FILES if not e.startswith("sharedindex."))
            if odd:
                row.stay("git-state", f"unfinished or private Git state ({', '.join(odd[:3])})")
        if any(files for _, _, files in os.walk(admin / "refs")):
            row.stay("git-state", "has refs of its own")
        if "config.worktree" in entries:
            code, out, err = git(repo, "config", "--file", str(admin / "config.worktree"), "--name-only", "--list")
            if code:
                raise ValueError(last_line(err))
            if odd := sorted(set(out.split()) - ADMIN_CONFIG):
                row.stay("git-state", f"has Git settings of its own ({odd[0]})")
        # Its own reflog goes with it: commits only that names could be collected afterwards.
        own = {word for name in ("logs/HEAD", "ORIG_HEAD", "REBASE_HEAD") if (admin / name).is_file()
               for line in (admin / name).read_text(errors="replace").splitlines() for word in line.split()[:2]}
        own = {sha for sha in own if SHA.match(sha) and set(sha) != {"0"}} - reflog - {row.head}
        if own:
            known = [*sorted(reflog), *([main.sha] if main.sha else [])]
            code, out, err = git(repo, "rev-list", "--count", "--ignore-missing", "--stdin",
                                 stdin="\n".join([*sorted(own), "--not", "--all", *known]) + "\n")
            if code:
                row.unsure("unreadable", f"its history could not be read ({last_line(err)})")
            elif out.strip() != "0":
                row.stay("unique-commits", f"{out.strip()} earlier commit(s) only its own history names")

    def check_merged(self, row: Row, repo: Path, main: Main) -> None:
        if not row.head or not SHA.match(row.head) or set(row.head) == {"0"}:
            row.stay("unmerged", "has no commit yet")
        elif main.error:
            row.unsure("server", main.error)
        else:
            code, _, err = git(repo, "merge-base", "--is-ancestor", row.head, main.sha)
            if code == 1:
                row.stay("unmerged", f"its commit is not in {main.name} on the server")
            elif code:
                row.unsure("unreadable", f"could not compare with {main.name} ({last_line(err)})")

    def check_files(self, row: Row, path: Path) -> None:
        code, out, err = git(path, "status", "--porcelain=v2", "--branch", "-z", "--untracked-files=all",
                             "--ignored=matching", "--no-renames")
        if code or err.strip():  # a folder it could not open is only a warning to Git
            row.unsure("unreadable", f"its files could not be read ({last_line(err)})")
            return
        records = [r for r in out.split("\0") if r]
        head = next((r.split()[-1] for r in records if r.startswith("# branch.oid ")), None)
        name = next((r.split(" ", 2)[-1] for r in records if r.startswith("# branch.head ")), None)
        if head != row.head or name != (row.branch or "(detached)"):
            row.stay("changed", "its branch or commit just moved")
        changed = [r for r in records if r[0] in "12u"]
        new = [r[2:] for r in records if r[0] == "?"]
        if changed:
            row.stay("changed", f"{len(changed)} changed file(s)")
        if new:
            row.stay("new-files", f"{len(new)} new file(s)")
        extra = self.extra.get(row.repo, [])
        problems = []
        for rel in sorted({cache_root(r[2:], extra) for r in records if r[0] == "!"}):
            why = cache_problem(path, rel, extra)
            if why:
                problems.append(f"{rel}: {why}")
            else:
                row.drops.append(rel)
        if problems:
            more = f" and {len(problems) - 3} more" if len(problems) > 3 else ""
            row.stay("ignored-files", "ignored files: " + "; ".join(problems[:3]) + more)

    # .... removing
    def recheck(self, listed: dict) -> Row:
        """The listed worktree judged from scratch; any difference from the list is a reason to stay."""
        repo = Path(listed["repo_path"])
        rows, err = self.registered(repo) if repo in self.repos else ([], "not a known repository")
        match = next(((row, info) for row, info in rows if row.path == listed["path"]), None)
        if not match:
            row = Row(listed["repo"], listed["repo_path"], listed["path"], listed["head"], listed["branch"])
            row.stay("changed", err or "no longer registered")
            return row
        main = server_main(repo, self.network_seconds)
        row = self.judge(repo, *match, [r.path for r, _ in rows], main, self.uses(), branch_reflogs(repo))
        if row.state == "removable" and row.confirmed() != listed:
            row.stay("changed", "it is not as it was when listed")
        return row

    def remove(self, listed: dict, record: Callable[[Row, str, str], None]) -> dict:
        """One worktree: check, record, `git worktree remove`, look. Never forced, never repeated."""
        row = self.recheck(listed)
        if row.state != "removable":
            return {"path": row.path, "result": "kept", "reasons": row.keep + row.unknown}
        path = Path(row.path)
        admin = Path(git(path, "rev-parse", "--absolute-git-dir")[1].strip())
        before = names_below(path)
        record(row, "removing", "")
        # Once more at the last moment: Git itself would delete a new ignored file without asking.
        last = Row(row.repo, row.repo_path, row.path, row.head, row.branch)
        try:
            self.check_files(last, path)
        except OSError as exc:
            last.unsure("unreadable", f"could not be read in full ({exc.strerror})")
        if last.state != "removable" or last.drops != row.drops:
            record(row, "kept", "its files changed just before the removal")
            return {"path": row.path, "result": "kept", "reasons": last.keep + last.unknown
                    or [{"code": "changed", "text": "its caches changed just before the removal"}]}
        code, _, err = git(row.repo_path, "worktree", "remove", row.path)
        gone, unregistered = not os.path.lexists(path), not admin.exists()
        if gone and unregistered:
            result, text = "removed", ""
        elif not gone and not unregistered and names_below(path) == before:
            result, text = "untouched", last_line(err)
        else:
            left = "the registration is left" if gone else "part of the folder is left"
            result, text = "partly-removed", f"{left} ({last_line(err)})"
        record(row, result, text)
        return {"path": row.path, "result": result, "error": text or None, "git_exit": code}


def names_below(path: Path) -> set[str]:
    return {os.path.join(folder, name) for folder, dirs, files in os.walk(path) for name in dirs + files}


def names(text: str, path: str) -> bool:
    return path in text and re.search(re.escape(path) + r"(?![\w.-])", text) is not None


def branch_reflogs(repo: Path) -> set[str]:
    """Commits the branches' own reflogs keep, which stay when a worktree goes."""
    found: set[str] = set()
    for folder, _, files in os.walk(repo / ".git" / "logs" / "refs"):
        for file in files:
            try:
                text = Path(folder, file).read_text(errors="replace")
            except OSError:
                continue  # fewer known commits can only keep more worktrees
            found.update(w for line in text.splitlines() for w in line.split()[:2] if SHA.match(w))
    return {sha for sha in found if set(sha) != {"0"}}


def newest_admin(admin: Path) -> float:
    files = [admin / n for n in ("HEAD", "index", "logs/HEAD", "ORIG_HEAD", "COMMIT_EDITMSG", "FETCH_HEAD")]
    return max((f.stat().st_mtime for f in files if f.exists()), default=time.time())


def newest_file(path: Path) -> float:
    """The latest change to a file or folder, not looking inside caches (but at their folders)."""
    newest = path.stat().st_mtime
    for folder, dirs, files in os.walk(path):
        for name in dirs + files:
            newest = max(newest, os.lstat(os.path.join(folder, name)).st_mtime)
        dirs[:] = [d for d in dirs if d not in CACHES and d not in PACKAGES]
    return newest


def measure(rows: list[Row], seconds: float) -> None:
    """Allocated size of each row by an idle-priority `du`, until the time is up."""
    prefix = [tool for tool in (shutil.which("nice"), "-n19") if shutil.which("nice")]
    prefix += [shutil.which("ionice"), "-c3"] if shutil.which("ionice") else []
    end = time.monotonic() + seconds
    for row in rows:
        left = end - time.monotonic()
        if left <= 0:
            break
        code, out, _ = execute([*prefix, "du", "-sx", "--block-size=1", "--", row.path], left)
        size = out.partition("\t")[0]
        row.size_bytes = int(size) if not code and size.isdigit() else None
