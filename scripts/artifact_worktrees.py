"""Which registered worktrees are finished: the checks behind `agentops artifacts report --worktrees`
and `agentops artifacts retire --worktrees LIST`.

Not a command of its own. `Survey.scan` sorts every registered worktree into removable, keep
(with reasons) and unknown; `Survey.remove` runs all checks again and then `git worktree remove`,
without force and without a second attempt. A check that fails or cannot see enough adds an
`unknown` reason, and a worktree with any reason stays.

`git worktree remove` refuses changed and untracked files but deletes ignored ones, so ignored
files are judged here: a cache may go only when every file in it is recognisably its tool's own.

Limits: a process in another mount namespace is found by device and inode, which an overlay
file system can hide; other users' processes hide their folder (see `process_uses`); and an
ignored file created between the last look and Git's own deletion would go with the worktree.
Some caches are known by name alone: files in .mypy_cache and .ruff_cache, and a virtual
environment's own scripts (bin/activate*, _virtualenv.py). A person's text under exactly such a
name, or listed in a rewritten RECORD, is not recognised.
"""
from __future__ import annotations

import base64
import csv
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import stat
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
# Everything else that Git ignores keeps the worktree, build output included.
PYC = re.compile(r"^[\w.+-]+\.(cpython|pypy|graalpy)-?\d+[\w.-]*\.pyc$")
TOOL_FILES = {  # every path a tool writes in its cache directory
    "__pycache__": PYC,
    ".pytest_cache": re.compile(r"^(README\.md|\.gitignore|CACHEDIR\.TAG|v/cache/(nodeids|lastfailed|stepwise))$"),
    ".ruff_cache": re.compile(r"^(\.gitignore|CACHEDIR\.TAG|\d+\.\d+\.\d+/\d+)$"),
    ".mypy_cache": re.compile(r"^(\.gitignore|CACHEDIR\.TAG|missing_stubs|\d+\.\d+/(@plugins_snapshot\.json|"
                              r"cache(\.\d+)?\.db|([\w@.-]+/)*[\w@.-]+\.(data|meta(_ex)?)\.(json|ff)))$"),
}
# No installer records what it put in node_modules, so nothing there can be told from a person's file.
NODE = "node_modules"
NODE_TEXT = "delete that folder yourself if nothing in it is yours"
# In a virtual environment any of these names keeps the worktree, at every depth.
PROTECTED = re.compile(
    r"^\.env(rc|\..*)?$|\.env$|^id_(rsa|dsa|ecdsa|ed25519)|^(credentials?|secrets?|tokens?|kubeconfig|"
    r"talosconfig)([_-][\w-]*)?(\.(json|ya?ml|toml|txt|ini|cfg|conf))?$|\.(db|sqlite3?|db3)(-wal|-shm|-journal)?$|"
    r"\.(key|pem|p12|pfx|kdbx|age|gpg|asc|log|jsonl|ndjson|dump|sql|bak)$", re.I)
# What creating a virtual environment writes besides packages. No checksum covers these, so the
# scripts among them are taken by their exact name; `written` close together is only an extra check.
VENV_FILES = re.compile(
    r"^(\.gitignore|\.lock|CACHEDIR\.TAG|pyvenv\.cfg|bin/(python(3(\.\d+)?)?|activate(\.(csh|fish|nu|xsh|ps1|bat))?|"
    r"Activate\.ps1|activate_this\.py|deactivate\.bat|pydoc\.bat)|lib64|"
    r"lib/python[\d.]+/site-packages/_virtualenv\.(py|pth))$")
VENV_LINKS = re.compile(r"^(bin/python(3(\.\d+)?)?|lib64)$")
VENV_SETTINGS = {"home", "implementation", "version", "version_info", "include-system-site-packages", "executable",
                 "command", "prompt", "uv", "virtualenv", "relocatable", "seed", "extends-environment", "base-prefix",
                 "base-exec-prefix", "base-executable"}
INSTALL_SECONDS = 120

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
    server: str = ""  # the address main was read from
    drops: list[str] = field(default_factory=list)  # ignored caches a removal deletes
    drops_id: str = ""  # changes with any file in them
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
        return {k: getattr(self, k) for k in ("repo", "repo_path", "path", "head", "branch", "server", "drops", "drops_id")}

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
    address: str = ""
    error: str = ""


def address_problem(configured: str, used: str) -> str | None:
    """Why this address cannot stand for the server: a rewritten one or a local path."""
    if configured != used:
        return "Git settings rewrite the server's address (insteadOf)"
    if re.match(r"^(https?|ssh|git)://[^/]", used) or re.match(r"^([^@/:\s]+@)?[^/:\s]{2,}:(?!:|//)", used):
        return None
    return "its remote is a local path, not a server"


def shown_address(url: str) -> str:
    """Without the user name, password and query an address can carry."""
    return re.sub(r"^(\w+://)[^/@]*@", r"\1", url).split("?")[0]


def server_main(repo: Path, timeout: float = NETWORK_SECONDS,
                problem: Callable[[str, str], str | None] = address_problem) -> Main:
    """The default branch on the server as it is now. Missing commits are fetched, but no ref,
    FETCH_HEAD or checkout changes."""
    code, out, _ = git(repo, "remote")
    remotes = out.split()
    remote = "origin" if "origin" in remotes else remotes[0] if len(remotes) == 1 else None
    if code or not remote:
        return Main(error="no remote named origin")
    _, configured, _ = git(repo, "config", "--get-all", f"remote.{remote}.url")
    code, used, err = git(repo, "ls-remote", "--get-url", remote)
    address, used = shown_address(used.strip()), used.strip()
    if code or (why := problem((configured.splitlines() or [""])[0], used)):
        return Main(address=address, error=last_line(err) if code else why)
    code, out, err = git(repo, "ls-remote", "--symref", remote, "HEAD", timeout=timeout)
    ref = re.search(r"^ref: refs/heads/(\S+)\tHEAD$", out, re.M)
    sha = re.search(r"^([0-9a-f]{40,64})\tHEAD$", out, re.M)
    if code or not ref or not sha:
        return Main(address=address, error="the server could not be read "
                    f"({last_line(err) if code else 'no main branch'})")
    main = Main(name=ref.group(1), sha=sha.group(1), address=address)
    if git(repo, "cat-file", "-e", main.sha + "^{commit}")[0]:
        code, _, err = git(repo, "-c", "gc.auto=0", "-c", "maintenance.auto=false", "fetch", "--quiet",
                           "--no-tags", "--no-prune", "--no-write-fetch-head", "--no-recurse-submodules",
                           "--refmap=", remote, f"refs/heads/{main.name}", timeout=timeout * 4)
        if code or git(repo, "cat-file", "-e", main.sha + "^{commit}")[0]:
            return Main(address=address, error="main could not be fetched "
                        f"({last_line(err) if code else 'it moved'})")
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
    # (device, inode) of folders and files used by processes with a mount namespace of their own,
    # where paths can read differently
    inodes: dict[tuple[int, int], str] = field(default_factory=dict)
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
    try:
        mounts_here = os.readlink(proc / "self/ns/mnt")
    except OSError:
        mounts_here = ""
    for pid in pids:
        base = proc / pid
        try:
            name = (base / "comm").read_text(errors="replace").strip()
            command = (base / "cmdline").read_bytes()
            who = f"process {pid} ({name})"
            if command:
                uses.commands.append((os.fsdecode(command).replace("\0", " "), who))
            try:
                try:
                    elsewhere = os.readlink(base / "ns/mnt") != mounts_here
                except FileNotFoundError:
                    elsewhere = True
                for link in [base / "cwd", base / "exe", base / "root", *(base / "fd").iterdir()]:
                    try:
                        uses.places.append((os.readlink(link).removesuffix(" (deleted)"), who))
                        if elsewhere:
                            found = os.stat(link)
                            uses.inodes[(found.st_dev, found.st_ino)] = who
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

def cache_root(rel: str) -> str:
    """The outermost part of an ignored path that has a cache's name, or the path itself."""
    parts = rel.rstrip("/").split("/")
    for i, part in enumerate(parts):
        if part in TOOL_FILES or part in (".venv", NODE):
            return "/".join(parts[:i + 1])
    return "/".join(parts)


def below(path: Path) -> list[tuple[str, os.stat_result]]:
    """(relative path, lstat) of everything in a folder; raises when a part cannot be read."""
    def fail(exc: OSError) -> None:
        raise exc
    return [(os.path.relpath(full, path), os.lstat(full)) for folder, dirs, files in os.walk(path, onerror=fail)
            for full in (os.path.join(folder, name) for name in dirs + files)]


def cache_problem(root: Path, rel: str, deep: bool = True) -> str | None:
    """None when `rel` is on the reviewed list and its tool made everything in it; otherwise why
    not. `deep` False skips the slow comparison of installed packages. Raises OSError when it
    cannot be read in full."""
    path, name = root / rel, rel.rsplit("/", 1)[-1]
    if name == "result" or name.startswith("result-"):
        nix = path.is_symlink() and os.readlink(path).startswith("/nix/store/")
        return None if nix else "not on the reviewed list"
    if name not in TOOL_FILES and name != ".venv":
        return "not on the reviewed list"
    if path.is_symlink() or not path.is_dir():
        return "not a folder"
    if name == ".venv" and not deep:
        return None
    entries = below(path)
    if name == ".venv":
        return venv_problem(path, entries)
    for file, info in entries:
        if stat.S_ISDIR(info.st_mode):
            if name == "__pycache__":
                return f"holds a folder ({file})"
        elif not stat.S_ISREG(info.st_mode) or not TOOL_FILES[name].search(file) or not genuine(path / file):
            return f"holds a file its tool did not write ({file})"
    return None


def genuine(file: Path) -> bool:
    """The content fits the name, for the files whose content is known."""
    name = file.name
    if name.endswith(".pyc"):
        with open(file, "rb") as handle:
            return handle.read(4)[2:] == b"\r\n"  # the end of every Python magic number
    if name in ("nodeids", "lastfailed", "stepwise"):
        try:
            json.loads(file.read_bytes())
        except ValueError:
            return False
    if name == ".lock":
        return file.stat().st_size == 0
    if name == "pyvenv.cfg":
        lines = file.read_text(encoding="utf-8", errors="replace").splitlines()
        return all(line.partition("=")[0].strip() in VENV_SETTINGS for line in lines if line.strip())
    if name in ("README.md", ".gitignore", "CACHEDIR.TAG"):
        with open(file, "rb") as handle:
            text = handle.read(401)
        rules = [line for line in text.splitlines() if line.strip() and not line.startswith(b"#")]
        return len(text) <= 400 and (text.startswith(b"# pytest cache directory #") if name == "README.md" else
                                     text.startswith(b"Signature: 8a477f597d28d172789f06886806bc55")
                                     if name == "CACHEDIR.TAG" else rules == [b"*"])
    return True


def written(info: os.stat_result) -> float:
    """When a file last changed. The inode's own time counts too: a copy can bring an old mtime."""
    return max(info.st_mtime, info.st_ctime)


def foreign_problem(entries: list[tuple[str, os.stat_result]]) -> str | None:
    """Protected names and repositories (bare ones too) in an environment."""
    names = {rel for rel, _ in entries}
    for rel, info in entries:
        name = rel.rsplit("/", 1)[-1]
        if not stat.S_ISDIR(info.st_mode) and PROTECTED.search(name):
            return f"holds a protected file ({rel})"
        if name == ".git" or (name == "HEAD" and {rel[:-4] + "objects", rel[:-4] + "refs"} <= names):
            return f"holds a Git repository ({rel})"
    return None


def venv_problem(path: Path, entries: list[tuple[str, os.stat_result]]) -> str | None:
    """Every file is the environment's own, compiled Python, or has the checksum its package's
    RECORD gives."""
    if why := foreign_problem(entries):
        return why
    if not (path / "pyvenv.cfg").is_file():
        return "not a Python environment"
    sums: dict[str, str] = {}
    for record in path.glob("lib/python*/site-packages/*.dist-info/RECORD"):
        site = record.parent.parent.relative_to(path)
        with open(record, newline="", encoding="utf-8", errors="surrogateescape") as handle:
            for row in csv.reader(handle):
                if len(row) > 1:
                    sums[os.path.normpath(site / row[0])] = row[1]
        sums[str(record.relative_to(path))] = "itself"
    made = []
    for rel, info in entries:
        if stat.S_ISDIR(info.st_mode):
            continue
        if stat.S_ISLNK(info.st_mode):
            if not VENV_LINKS.search(rel):
                return f"holds a link its installer did not make ({rel})"
        elif VENV_FILES.search(rel):
            if not stat.S_ISREG(info.st_mode) or not genuine(path / rel):
                return f"holds a file its installer did not write ({rel})"
            made.append(written(info))
        elif re.search(r"(^|/)__pycache__/[^/]+$", rel) and PYC.search(rel.rsplit("/", 1)[-1]):
            if not genuine(path / rel):
                return f"holds a file its installer did not write ({rel})"
        elif sums.get(rel) != "itself":
            kind, _, value = sums.get(rel, "").partition("=")
            if not stat.S_ISREG(info.st_mode) or kind not in ("sha256", "sha384", "sha512"):
                return f"holds a file its installer did not record ({rel})"
            with open(path / rel, "rb") as handle:
                digest = hashlib.file_digest(handle, kind).digest()
            if base64.urlsafe_b64encode(digest).decode().rstrip("=") != value.rstrip("="):
                return f"holds a file changed since its installation ({rel})"
    if max(made) - min(made) > INSTALL_SECONDS:
        return "its own files changed after it was made"
    return None


def contents_id(root: Path, drops: list[str]) -> str:
    """Changes when anything in the caches is added, removed, replaced or written."""
    seen = hashlib.sha256()
    for drop in drops:
        path = root / drop
        found = below(path) if path.is_dir() and not path.is_symlink() else []
        for rel, info in sorted([("", os.lstat(path)), *found], key=lambda entry: entry[0]):
            seen.update(repr((drop, rel, info.st_mode, info.st_ino, info.st_size, info.st_mtime_ns,
                              info.st_ctime_ns)).encode("utf-8", "surrogateescape"))
    return seen.hexdigest()[:16]


# ------------------------------------------------------------------------------- survey

class Survey:
    def __init__(self, repos: list[Path], *, idle_days: float = IDLE_DAYS, now: float | None = None,
                 processes: Callable[[], Uses] = process_uses, sessions: Callable[[float], Uses] = session_uses,
                 pulls: Callable[[Path], dict] = merged_pulls, network_seconds: float = NETWORK_SECONDS,
                 address: Callable[[str, str], str | None] = address_problem):
        self.repos, self.idle_days, self.now = repos, idle_days, now
        self.processes, self.sessions, self.pulls = processes, sessions, pulls
        self.network_seconds, self.address = network_seconds, address
        self.mains: dict[Path, Main] = {}  # as the last scan read them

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
                lambda pair: server_main(pair[0], self.network_seconds, self.address) if pair[1][0] else Main(),
                zip(self.repos, listed))))
            self.mains = {repo: main for repo, main in mains.items() if main.address or main.error}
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
        row.server = main.address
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
        used = newest_admin(admin)
        if not row.keep:
            entries = below(path)
            if held := write_protected(path, entries):
                row.stay("write-protected", f"write-protected ({held})")
            for info in (path.stat(), *(info for _, info in entries)):  # caches included
                used = max(used, info.st_mtime)
                who = next((u.inodes[key] for u in uses if (key := (info.st_dev, info.st_ino)) in u.inodes), None)
                if who and not any(k["code"] == "in-use" for k in row.keep):
                    row.stay("in-use", f"used by {who}")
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
        problems = []
        rels = {cache_root(r[2:]) for r in records if r[0] == "!"}
        for rel in sorted(rels):
            if rel.rsplit("/", 1)[-1] == NODE:
                row.stay("node-modules", f"{rel}; {NODE_TEXT}")
                continue
            why = cache_problem(path, rel, deep=not row.keep)
            if why:
                problems.append(f"{rel}: {why}")
            else:
                row.drops.append(rel)
        if problems:
            more = f" and {len(problems) - 3} more" if len(problems) > 3 else ""
            row.stay("ignored-files", "ignored files: " + "; ".join(problems[:3]) + more)
        elif not row.keep:
            row.drops_id = contents_id(path, row.drops)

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
        main = server_main(repo, self.network_seconds, self.address)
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
        if last.state != "removable" or (last.drops, last.drops_id) != (row.drops, row.drops_id):
            record(row, "kept", "its files changed just before the removal")
            return {"path": row.path, "result": "kept", "reasons": last.keep + last.unknown
                    or [{"code": "changed", "text": "its caches changed just before the removal"}]}
        code, _, err = git(row.repo_path, "worktree", "remove", row.path)
        gone, unregistered = not os.path.lexists(path), not admin.exists()
        if gone and unregistered:
            # Only Git's own success makes it this run's removal.
            result, text = ("removed", "") if code == 0 else ("gone", f"not removed by this run ({last_line(err)})")
        elif not gone and not unregistered and names_below(path) == before:
            result, text = "untouched", last_line(err)
        elif not gone and unregistered and names_below(path) == before:
            result, text = "partly-removed", (f"every file is still there, only the registration is gone "
                                              f"({last_line(err)}); register it again with: "
                                              + register_again(row, admin.name))
        else:
            left = "the registration is left" if gone else "part of the folder is left"
            result, text = "partly-removed", f"{left} ({last_line(err)})"
        record(row, result, text)
        return {"path": row.path, "result": result, "error": text or None, "git_exit": code}


def write_protected(path: Path, entries: list[tuple[str, os.stat_result]]) -> str | None:
    """The first thing a removal could not or should not delete: Git unregisters a worktree even
    when deleting its folder fails. Read-only files inside a cache are ordinary, folders are not."""
    if not os.access(path.parent, os.W_OK | os.X_OK):
        return "the folder above it"
    if not os.access(path, os.W_OK | os.X_OK):
        return "its own folder"
    for rel, info in entries:
        if stat.S_ISDIR(info.st_mode):
            if not os.access(path / rel, os.W_OK | os.X_OK):
                return rel
        elif not stat.S_ISLNK(info.st_mode) and not os.access(path / rel, os.W_OK):
            if cache_root(rel).rsplit("/", 1)[-1] not in (*TOOL_FILES, ".venv"):
                return rel
    return None


def register_again(row: Row, name: str) -> str:
    """Shell commands that register a folder Git forgot, without touching its files: a new, empty
    worktree gives the registration the folder's `.git` still names, and `repair` points it back."""
    repo, path, new = shlex.quote(row.repo_path), shlex.quote(row.path), f'"$T"/{shlex.quote(name)}'
    at = f"{new} {shlex.quote(row.branch)}" if row.branch else f"--detach {new} {row.head}"
    return (f"T=$(mktemp -d) && git -C {repo} worktree add --no-checkout {at} && git -C {repo} worktree repair {path}"
            f' && rm {new}/.git && rmdir {new} "$T" && git -C {path} reset -q')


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
