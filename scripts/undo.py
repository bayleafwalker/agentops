#!/usr/bin/env python3
"""Take back the file changes of one agent turn, shell commands included: `agentops undo`.

  agentops undo list               turns that can be taken back
  agentops undo turn [ID]          show what would change, ask, then put the files back
  agentops undo switch on          start saving turns, for Claude Code and Codex (off, status; --dry-run)
  agentops undo prune              remove old save points now (happens by itself)

In a repository this is about that folder. Elsewhere it is about sessions and all the
repositories a turn worked in; SESSION:N means that everywhere.

Hooks record a repository before a turn first touches it and at the end of the turn.
Taking a turn back changes only the files that differ between the two, and only while they
are still as the turn left them; a file that somebody changed later stops the whole undo with the reason. An undo is
recorded the same way, so it can be taken back too.

Git's history, branches, stash and remotes are never changed. Ignored files, files that
look like secrets, files over 10 MB and nested repositories are never copied, so they are
not covered. Save points are plain files under ~/.local/state/agentops/undo (or
$XDG_STATE_HOME; $AGENTOPS_UNDO_HOME overrides both), readable by this login only.

Exit status: 0 done or nothing to do, 1 failed (the message says what changed, if anything),
2 usage, 3 no such turn, 5 refused or changed since the preview, 75 another save or undo is running.

Details: docs/runbooks/undo.md
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import select
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import zlib
from pathlib import Path

from turn_undo import touch

MAX_FILE = 10 * 1024 * 1024  # a larger file is left out
MAX_NEW = 100 * 1024 * 1024  # bytes one save point may add
MAX_FOLDER_FILES = 1000  # new files in one folder before the folder is left out
MAX_NEW_FILES = 5000  # new files in all
MIN_FREE = 200 * 1024 * 1024
TURN_DAYS, TURN_MAX = 7, 200  # per folder
UNDO_DAYS, UNDO_MAX = 30, 100
STORE_MAX = 1024 * 1024 * 1024  # all folders together
PRUNE_EVERY = 6 * 3600
STAGE = ".agentops-undo-"
KEPT = "edited-"
STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
SEALED = "goes through the Git filter"
NOT_COVERED = ("Covered are repositories that the agent's own commands and edits named, from that moment on; "
               "what a script changes elsewhere is not seen.\nNever taken back: commits, branches, pushes, messages, databases, running programs, "
               "files outside Git working folders and files Git ignores.\n"
               "Not seen: what goes on after \"Move to background and exit\", or detached with & or nohup. What goes on after /clear holds "
               "others back, but belongs to no turn. Your own edits made during the turn are taken back too.")

SECRET_NAME = re.compile(
    r"""^\.env([-_.].+|rc)?$|\.env$|\.(pem|key|p12|pfx|jks|keystore|kdbx|ppk|gpg|age|tfvars|tfstate|keytab|ovpn|pkcs12)$|\.tfstate\.
    |^id_(rsa|dsa|ecdsa|ed25519)(?!.*\.pub$)|^\.(netrc|npmrc|pypirc|pgpass|git-credentials|htpasswd|s3cfg|boto|dockercfg|my\.cnf)$|^token(\.txt)?$|^htpasswd$
    |^\.?(credentials?|secrets?|auth|pass(word|wd|phrase|code)s?|api[-_]?keys?|access[-_]?tokens?|vault[-_]?pass(word)?)(\.(json|ya?ml|toml|txt|ini|env|cfg))?$|^(service[-_]account|client_secret).*\.json$|^kubeconfig""",
    re.I | re.X)
SECRET_SAMPLE = re.compile(r"\.(example|sample|template|dist)$", re.I)
SECRET_DIR = {".ssh", ".gnupg", ".aws", ".kube", ".docker", ".password-store"}
SECRET_TEXT = {  # fixed start -> the rest; looking for the start first keeps this fast
    b"PRIVATE KEY-----": b"", b"github_pat_": rb"\w{50}", b"AKIA": rb"[0-9A-Z]{16}\b", b"sk-": rb"[A-Za-z0-9_-]{40}",
    b"sk_live_": rb"\w{16}", b"rk_live_": rb"\w{16}", b"AIza": rb"[\w-]{35}", b"GOCSPX-": rb"[\w-]{20}",
    b"eyJ": rb"[\w-]{8,}\.eyJ[\w-]{8,}\.[\w-]{10}", b"://": rb"[\w.+-]{0,64}:(?![$<{]|(?i:password|postgres)@)[^\s:/@\"']{8,200}@",
    **{k: rb"[\"'\s:=]{1,8}[A-Za-z0-9/+]{40}" for k in (b"aws_secret_access_key", b"AWS_SECRET_ACCESS_KEY")},
    b"xox": rb"[baprs]-[A-Za-z0-9-]{20}", b"glpat-": rb"[\w-]{20}", b"AGE-SECRET-KEY-1": rb"[A-Z0-9]",
    **{b"gh%c_" % c: rb"[A-Za-z0-9]{36}" for c in b"pousr"}}


class Refused(Exception):
    """A clear reason to do nothing."""

    def __init__(self, message: str, why: str = "", fix: str = "", code: int = 5):
        super().__init__(message)
        self.why, self.fix, self.code = why, fix, code


# --- Git and the folder -------------------------------------------------------------

class Repo:
    """One Git working folder, read without taking locks or running a file watcher."""

    def __init__(self, start: str):
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1",
                        GIT_LITERAL_PATHSPECS="0", LC_ALL="C")
        self.top = start
        if not os.path.isdir(start):
            raise Refused("the folder does not exist")
        done = self.run("rev-parse", "--show-toplevel", "--absolute-git-dir", "--show-object-format", check=False)
        lines = os.fsdecode(done.stdout).splitlines()
        if done.returncode or len(lines) != 3:
            err = os.fsdecode(done.stderr)
            if "dubious ownership" in err:
                raise Refused("Git does not trust this folder", "it belongs to another user")
            raise Refused("not a Git working folder", "undo compares files with what Git knows",
                          "run it inside a Git working folder")
        self.top, self.gitdir, self.algo = lines
        self._trees: dict[str, dict] = {}

    def argv(self, *args: str) -> list[str]:
        return ["git", "-c", "core.fsmonitor=false", "-c", "core.quotePath=false", "-C", self.top, *args]

    def run(self, *args: str, data: bytes | None = None, check: bool = True, index: str | None = None):
        env = {**self.env, "GIT_INDEX_FILE": index} if index else self.env
        feed = {"input": data} if data is not None else {"stdin": subprocess.DEVNULL}
        done = subprocess.run(self.argv(*args), capture_output=True, env=env, **feed)
        if check and done.returncode:
            raise Refused(f"git {args[0]} failed", os.fsdecode(done.stderr).strip()[:300], code=1)
        return done

    def together(self, *commands: tuple[str, ...]) -> tuple[list[bytes], bytes]:
        """Output of read-only commands run side by side, and the warnings of the first."""
        procs = [subprocess.Popen(self.argv(*c), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL if n else subprocess.PIPE, env=self.env)
                 for n, c in enumerate(commands)]
        try:
            out, errors = zip(*[p.communicate() for p in procs])
        finally:
            for p in procs:
                if p.poll() is None:
                    p.kill()
                    p.wait()
        for command, p in zip(commands, procs):
            if p.returncode and command[0] != "config":  # config: 1 means "not set"
                raise Refused(f"git {command[0]} failed", code=1)
        return list(out), errors[0]

    def oid(self, data: bytes) -> str:
        return hashlib.new(self.algo, b"blob %d\0" % len(data) + data).hexdigest()

    def tree(self, commit: str) -> dict[str, tuple[str, str]]:
        if commit not in self._trees:
            done = self.run("ls-tree", "-r", "-z", "--full-tree", commit, check=False)
            if done.returncode:
                raise Refused(f"commit {commit[:9]} is no longer in this repository",
                              "the save point needs it to know the unchanged files")
            tree = {}
            for row in done.stdout.split(b"\0")[:-1]:
                meta, name = row.split(b"\t", 1)
                mode, _, oid = meta.decode().split()
                tree[os.fsdecode(name)] = (mode, oid)
            self._trees[commit] = tree
        return self._trees[commit]

    def present(self, oids) -> set[str]:
        oids = sorted(set(oids))
        if not oids:
            return set()
        out = self.run("cat-file", "--batch-check", data="".join(o + "\n" for o in oids).encode()).stdout
        return {o for o, line in zip(oids, out.decode().splitlines()) if " blob " in line}

    def blob(self, oid: str) -> bytes:
        done = self.run("cat-file", "blob", oid, check=False)
        if done.returncode or self.oid(done.stdout) != oid:
            raise Refused(f"content {oid[:9]} is no longer in this repository")
        return done.stdout

    def abs(self, path: str) -> str:
        return os.path.join(self.top, path)


# --- The store ----------------------------------------------------------------------

def store_root() -> Path:
    return Path(touch.root())


def write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


class Store:
    """Save points of one working folder. Content is kept once, under its Git blob id."""

    def __init__(self, top: str):
        self.top = top
        self.dir = store_root() / hashlib.sha256(os.fsencode(os.path.realpath(top))).hexdigest()[:16]

    @classmethod
    def at(cls, folder: Path) -> "Store":
        store = cls.__new__(cls)
        store.dir, store.top = folder, ""
        return store

    @contextlib.contextmanager
    def locked(self, wait: float = 2):
        self.dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(self.dir / "lock", "a") as handle:
            until = time.monotonic() + wait
            while True:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    if not self._same_lock(handle):  # the store was removed by age meanwhile
                        with self.locked(wait):
                            yield self
                        return
                    break
                except BlockingIOError:
                    if time.monotonic() > until:
                        raise Refused("another save point or undo is running in this folder",
                                      fix="try again in a moment", code=75) from None
                    time.sleep(0.02)
            if not (self.dir / "folder.json").exists():
                write_atomic(self.dir / "folder.json", json.dumps({"path": self.top}).encode())
            yield self

    def _same_lock(self, handle) -> bool:
        with contextlib.suppress(OSError):
            return os.stat(self.dir / "lock").st_ino == os.fstat(handle.fileno()).st_ino
        return False

    def blob_path(self, oid: str) -> Path:
        return self.dir / "blobs" / oid[:2] / oid[2:]

    def has(self, oid: str) -> bool:
        return self.blob_path(oid).exists()

    def put(self, oid: str, data: bytes) -> None:
        if not self.has(oid):
            write_atomic(self.blob_path(oid), data)

    def get(self, repo: Repo, oid: str) -> bytes:
        """Checked content; Git's own copy when this store has none or a damaged one."""
        with contextlib.suppress(OSError):
            data = self.blob_path(oid).read_bytes()
            if repo.oid(data) == oid:
                return data
        return repo.blob(oid)

    def saves(self) -> list[dict]:
        found = []
        for path in sorted((self.dir / "saves").glob("*.json")):
            with contextlib.suppress(OSError, ValueError):
                found.append(json.loads(path.read_bytes()))
        return found

    def history(self) -> list[dict]:
        """The save points, and between them the turns that could not be saved (written without the lock)."""
        found = [(s["id"], s["id"], s) for s in self.saves()]
        times = [(s["id"], s["time"]) for _, _, s in found]
        for path in (self.dir / "missed").glob("*.json"):
            with contextlib.suppress(OSError, ValueError, KeyError):
                record = json.loads(path.read_bytes())
                number = max((i for i, when in times if when <= record["time"]), default=0) + 0.5
                found.append((number, record["time"], {"id": number, "state": None, "kind": "blind", **record}))
        return [record for _, _, record in sorted(found, key=lambda row: row[:2])]

    def save(self, state: dict, goal: dict | None = None, full: bool = True, **record) -> dict:
        """Record a state. With a goal it is an undo: open until `close`, so that a kill can be told."""
        record = {"id": self.next(), "time": time.time(), "state": self._keep(state), **record}
        path = self._path(record["id"])
        if goal is not None:
            record["goal"] = self._keep(goal)
            # Written now, so that closing needs no more space on the disk.
            write_atomic(path.with_suffix(".done"), json.dumps({**record, "complete": full}).encode())
        write_atomic(path, json.dumps(record).encode())
        return record

    def _keep(self, state: dict) -> str:
        raw = json.dumps(state, sort_keys=True).encode()
        name = hashlib.sha256(raw).hexdigest()
        if not (self.dir / "states" / name).exists():
            write_atomic(self.dir / "states" / name, zlib.compress(raw, 1))
        return name

    def _path(self, number: int) -> Path:
        return self.dir / "saves" / f"{number:08d}.json"

    def close(self, record: dict) -> None:
        os.replace(self._path(record["id"]).with_suffix(".done"), self._path(record["id"]))

    def next(self) -> int:
        return max((int(p.stem) for p in (self.dir / "saves").glob("*.json")), default=0) + 1

    def drop(self, number: int) -> None:
        self._path(number).unlink(missing_ok=True)
        self._path(number).with_suffix(".done").unlink(missing_ok=True)

    def state(self, record: dict, which: str = "state") -> dict:
        try:
            raw = zlib.decompress((self.dir / "states" / record[which]).read_bytes())
        except (OSError, zlib.error):
            raw = b""
        if hashlib.sha256(raw).hexdigest() != record[which]:
            raise Refused("the save point is damaged or gone", code=1)
        return json.loads(raw)

    def groups(self) -> list[list[dict]]:
        """Save points that belong together, oldest first."""
        groups: dict[int, list[dict]] = {}
        for record in self.saves():
            groups.setdefault(record.get("of") or record["id"], []).append(record)
        return [g for _, g in sorted(groups.items())]

    def prune(self, now: float) -> tuple[int, list[list[dict]]]:
        """Remove old turns and undos, then everything no save point refers to."""
        groups = self.groups()
        kept: list[list[dict]] = []
        for undo, days, most in ((False, TURN_DAYS, TURN_MAX), (True, UNDO_DAYS, UNDO_MAX)):
            mine = [g for g in groups if (g[0]["kind"] == "undo") is undo]
            fresh = [g for g in mine if g[-1]["time"] > now - days * 86400][-most:]
            kept += fresh
            for record in (r for g in mine if g not in fresh for r in g):
                self.drop(record["id"])
        for path in (self.dir / "missed").glob("*"):
            if path.stat().st_mtime < now - TURN_DAYS * 86400:
                path.unlink(missing_ok=True)
        return self.sweep(kept), kept

    def sweep(self, groups: list[list[dict]]) -> int:
        names, oids = set(), set()
        for record in (r for g in groups for r in g):
            for which in ("state", "goal"):
                if record.get(which) is None or record[which] in names:
                    continue
                names.add(record[which])
                with contextlib.suppress(Refused):
                    for wt, idx in self.state(record, which)["entries"].values():
                        oids.add(wt[1] if wt and wt[0] != "x" else None)
                        oids.add(idx[1] if idx else None)
        size = 0
        for path in [p for p in self.dir.glob("states/*")] + [p for p in self.dir.glob("blobs/*/*")]:
            blob = path.parent.parent.name == "blobs"
            if (path.parent.name + path.name in oids) if blob else (path.name in names):
                size += path.stat().st_size
            else:
                path.unlink(missing_ok=True)
        return size


def prune_all(now: float | None = None) -> None:
    """Apply the limits to every folder's save points. One that is in use now waits for the next time."""
    now = now or time.time()
    held: list[tuple[Store, int, list]] = []
    for folder in list(store_root().glob("*/folder.json")):
        store = Store.at(folder.parent)
        with contextlib.suppress(Refused, OSError), store.locked(wait=0):
            size, groups = store.prune(now)
            if groups or folder.stat().st_mtime > now - UNDO_DAYS * 86400:
                held.append((store, size, groups))
            else:
                shutil.rmtree(store.dir)
    total = sum(size for _, size, _ in held)
    turns = sorted(((g[-1]["time"], n, g) for n, (_, _, groups) in enumerate(held) for g in groups
                    if g[0]["kind"] != "undo"), key=lambda t: t[0])
    while total > STORE_MAX and turns:
        _, number, group = turns.pop(0)
        store, size, groups = held[number]
        with contextlib.suppress(Refused, OSError), store.locked(wait=0):
            for record in group:
                store.drop(record["id"])
            groups.remove(group)
            smaller = store.sweep(store.groups())
            held[number] = (store, smaller, groups)
            total += smaller - size
    for old in store_root().glob("sessions/*"):
        with contextlib.suppress(OSError):
            if old.stat().st_mtime < now - UNDO_DAYS * 86400:
                old.unlink()


def prune_soon() -> None:
    """Now and then, in a process of its own, so that nobody waits for it."""
    stamp = store_root() / "pruned"
    with contextlib.suppress(OSError):
        if stamp.exists() and stamp.stat().st_mtime > time.time() - PRUNE_EVERY:
            return
        stamp.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        stamp.touch()
        subprocess.Popen([sys.executable, os.path.abspath(__file__), "prune"], start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# --- What the folder looks like -----------------------------------------------------
#
# A state is the commit plus every path that differs from it: {path: [wt, idx]}.
# wt is None (absent), ["f", blob id, executable, permissions or None], ["l", blob id of the
# link text] or ["x", why it was not saved, [size, mtime]]. idx is the staged entry:
# None, [mode, blob id] or ["new", None] for `git add -N`.

def is_secret(path: str) -> bool:
    parts = path.split("/")
    return (any(p in SECRET_DIR for p in parts[:-1])
            or bool(SECRET_NAME.search(parts[-1]) and not SECRET_SAMPLE.search(parts[-1])))


def holds_secret(data: bytes) -> bool:
    for start, rest in SECRET_TEXT.items():
        at = data.find(start)
        while at >= 0:
            if re.compile(rest).match(data, at + len(start)):
                return True
            at = data.find(start, at + 1)
    return False


def same(a, b) -> bool:
    if a is None or b is None or a[0] != b[0]:
        return a is b
    if a[0] == "f":
        return a[1:3] == b[1:3] and (a[3] is None or b[3] is None or a[3] == b[3])
    return a == b


def crowded(paths: list[str]) -> set[str]:
    """Folders with too many new files, the innermost ones that explain the number."""
    counts: dict[str, int] = {}
    for path in paths:
        while "/" in path:
            path = path.rsplit("/", 1)[0]
            counts[path] = counts.get(path, 0) + 1
    out: set[str] = set()

    def leave_out(folder: str) -> None:
        out.add(folder)
        number, parent = counts[folder], folder
        while "/" in parent:
            parent = parent.rsplit("/", 1)[0]
            counts[parent] -= number

    for folder in sorted(counts, key=lambda f: -f.count("/")):
        if counts[folder] > MAX_FOLDER_FILES:
            leave_out(folder)
    total = len(paths) - sum(counts[f] for f in out if not any(p in out for p in parents(f)))
    for folder in sorted((f for f in counts if "/" not in f and f not in out), key=lambda f: -counts[f]):
        if total <= MAX_NEW_FILES:
            break
        total -= counts[folder]
        leave_out(folder)
    if total > MAX_NEW_FILES:
        raise Refused(f"more than {MAX_NEW_FILES} new files lie directly in this folder")
    return out


def parents(path: str) -> list[str]:
    parts = path.split("/")[:-1]
    return ["/".join(parts[:i]) for i in range(len(parts), 0, -1)]


class Scanner:
    def __init__(self, repo: Repo, store: Store, write: bool):
        self.repo, self.store, self.write = repo, store, write
        self.budget = MAX_NEW
        self.cache_path = store.dir / "statcache.json"
        try:
            self.old = json.loads(self.cache_path.read_bytes())
        except (OSError, ValueError):
            self.old = {}
        self.cache: dict[str, list] = {}
        last = next((s for s in reversed(store.saves()) if s.get("state")), None)
        prior = {}
        with contextlib.suppress(Refused):
            prior = store.state(last) if last else {}
        self.known = {p for p, (wt, _) in prior.get("entries", {}).items() if not wt or wt[0] != "x"}
        self.sealed = {p: wt[1] for p, (wt, _) in prior.get("entries", {}).items()
                       if wt and wt[0] == "x" and wt[1].startswith(SEALED)}
        self.was_ignored = {*prior.get("ignored", ()), *prior.get("was_ignored", ())}

    def keep(self, oid: str, data: bytes) -> bool:
        if not self.store.has(oid):
            if len(data) > self.budget:
                return False
            self.budget -= len(data)
            if self.write:
                self.store.put(oid, data)
        return True

    def capture(self, path: str):
        full = self.repo.abs(path)
        for _ in range(3):
            try:
                info = os.lstat(full)
            except (FileNotFoundError, NotADirectoryError):
                return None
            mark = [info.st_size, info.st_mtime_ns]
            if stat.S_ISLNK(info.st_mode):
                text = os.fsencode(os.readlink(full))
                oid = self.repo.oid(text)
                self.keep(oid, text)
                return ["l", oid]
            if not stat.S_ISREG(info.st_mode):
                return ["x", "not a regular file", mark]
            if path in self.sealed:
                return ["x", self.sealed[path], mark]
            if is_secret(path):
                return ["x", "looks like a secret", mark]
            if info.st_size > MAX_FILE:
                return ["x", f"larger than {MAX_FILE >> 20} MB", mark]
            perm = stat.S_IMODE(info.st_mode) & 0o777
            key = [*mark, info.st_ctime_ns, info.st_ino, perm]
            hit = self.old.get(path)
            if hit and hit[0] == key and (hit[1][0] == "x" or self.store.has(hit[1][1])):
                self.cache[path] = hit
                return hit[1]
            try:
                fd = os.open(full, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, "rb") as handle:
                    data = handle.read(MAX_FILE + 1)
                    after = os.fstat(handle.fileno())
            except FileNotFoundError:
                continue
            except OSError as exc:
                return ["x", f"cannot be read ({exc.strerror})", mark]
            if (after.st_size, after.st_mtime_ns, after.st_ino) != (info.st_size, info.st_mtime_ns, info.st_ino) \
                    or len(data) != info.st_size:
                continue  # somebody is writing it
            if holds_secret(data):
                result = ["x", "contains what looks like a key", mark]
            else:
                oid = self.repo.oid(data)
                if not self.keep(oid, data):
                    return ["x", f"over {MAX_NEW >> 20} MB of changes in one save point", mark]
                result = ["f", oid, bool(perm & 0o100), perm]
            if max(info.st_mtime_ns, info.st_ctime_ns) < time.time_ns() - 1_000_000_000:
                self.cache[path] = [key, result]  # an edit in the same clock tick would go unseen
            return result
        return ["x", "kept changing while it was read", None]

    def ignored_before(self, path: str) -> bool:
        """Losing its ignore rule does not make a file fit to be copied; adding it to Git does."""
        return path in self.was_ignored or any(p + "/" in self.was_ignored for p in parents(path))

    def scan(self) -> dict:
        repo = self.repo
        for name in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply", "sequencer"):
            if os.path.exists(os.path.join(repo.gitdir, name)):
                raise Refused("a merge, rebase, cherry-pick or revert is unfinished",
                              fix="finish or abort it with Git, then try again")
        (status, folders, attributes, config), warnings = repo.together(
            ("status", "--porcelain=v2", "--branch", "--no-ahead-behind", "-z", "--no-renames",
             "--untracked-files=all", "--ignored=matching", "--ignore-submodules=dirty"),
            ("ls-files", "-z", "--others", "--directory", "--exclude-standard"),
            ("ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", ":(glob)**/.gitattributes"),
            ("config", "-z", "--get-regexp", r"^(core\.(autocrlf|eol|attributesfile)|filter\..*\.(clean|process))$"))
        head = branch = ""
        changed, new, ignored = [], [], []
        for row in status.split(b"\0")[:-1]:
            kind, text = row[:1], os.fsdecode(row[2:])
            if kind == b"#":
                name, _, value = text.partition(" ")
                head = value if name == "branch.oid" else head
                branch = value if name == "branch.head" else branch
            elif kind == b"1":
                changed.append(text.split(" ", 7))
            elif kind == b"?":
                new.append(text)
            elif kind == b"!":
                ignored.append(text)
            else:
                raise Refused("a merge has conflicts that are not resolved")
        if head == "(initial)":
            raise Refused("this repository has no commit yet", fix="make a first commit")

        entries: dict[str, list] = {}
        left: dict[str, str] = {}
        own = os.path.relpath(os.path.realpath(store_root()), os.path.realpath(repo.top)) + "/"
        nested = [p for p in new if p.endswith("/")]
        new = [p for p in new if not p.endswith("/") and not p.startswith(own)]
        left.update({p: "a nested Git repository" for p in nested})
        left.update({f: "a folder that can't be read" for f in re.findall(
            r"could not open directory '(.+/)'", os.fsdecode(warnings))})
        if len(new) > 2 * MAX_NEW_FILES:
            self.known = set()
        too_many = crowded([p for p in new if p not in self.known])
        left.update({f + "/": f"over {MAX_FOLDER_FILES} new files" for f in too_many
                     if not any(p in too_many for p in parents(f))})
        attributed = bool(attributes or config or os.path.exists(os.path.join(repo.gitdir, "info/attributes"))
                          or os.path.exists(os.path.expanduser("~/.config/git/attributes")))
        tracked_sealed = self.find_sealed() if attributed else {}
        staged: dict[str, str] = {}
        exposed: list[str] = []
        for xy, sub, _mh, mode, _mw, _hh, oid, path in changed:
            if xy == ".A":
                idx = ["new", None]
            elif mode == "000000":
                idx = None
            else:
                idx = [mode, oid]
            if sub[0] == "S" or mode == "160000":
                at = subprocess.run(["git", "-C", repo.abs(path), "rev-parse", "HEAD"], env=repo.env,
                                    capture_output=True, stdin=subprocess.DEVNULL).stdout.decode()
                entries[path] = [["x", "a submodule", at], idx]
                continue
            if xy[0] == "A" and self.ignored_before(path):
                entries[path] = [["x", "ignored by Git before", None], idx]
                exposed.append(path)
                continue
            if xy[0] not in ".D":
                staged[path] = oid
            if xy[1] == "D":
                wt = None
            elif idx is None:  # out of the index; present only if Git lists it as new or ignored
                full = repo.abs(path)
                folder = os.path.isdir(full) and not os.path.islink(full)
                wt = ["x", "ignored by Git", None] if os.path.lexists(full) and not folder else None
            else:
                wt = self.capture(path)
            entries[path] = [wt, idx]
        for path in new:
            if self.ignored_before(path):
                exposed.append(path)
                entries[path] = [["x", "ignored by Git before", None], entries.get(path, [None, None])[1]]
            elif path in self.known or not any(p in too_many for p in parents(path)):
                entries[path] = [self.capture(path), entries.get(path, [None, None])[1]]
        for path in self.known - set(entries):  # gone from a folder that is left out as a whole
            if any(p in too_many for p in parents(path)):
                entries[path] = [self.capture(path), None]
        if attributed:
            for path, idx in self.converted(tracked_sealed):
                if path not in entries:
                    entries[path] = [self.capture(path), idx]
        self.keep_staged({p: o for p, o in staged.items() if p not in self.sealed})
        state = {"head": head, "branch": branch, "entries": entries, "left": left, "ignored": sorted(ignored),
                 "was_ignored": sorted(exposed), "folders": self.folder_modes(new),
                 "dirs": sorted(d for d in os.fsdecode(folders).split("\0") if d.endswith("/"))}
        if self.write:
            write_atomic(self.cache_path, json.dumps(self.cache).encode())
        return state

    def find_sealed(self) -> set[str]:
        """Files that a Git filter changes, for example encrypts. Their clear text is not for this store."""
        out = self.repo.run("ls-files", "-z", "--cached", "--others", "--exclude-standard", "--",
                            ":(exclude,attr:!filter)").stdout
        if not out:
            return set()
        rows = os.fsdecode(self.repo.run("check-attr", "-z", "--stdin", "filter", data=out).stdout).split("\0")
        found = {path: value for path, value in zip(rows[0::3], rows[2::3]) if value not in ("unset", "unspecified")}
        self.sealed.update({p: f"{SEALED} {show(v)}" for p, v in found.items() if v != "lfs"})
        return set(found)

    def converted(self, filtered: set[str]):
        """Unchanged files whose bytes differ from Git's copy (line endings, filters)."""
        out = self.repo.run("ls-files", "-z", "--format=%(objectmode) %(objectname) %(objectsize) %(path)").stdout
        for row in out.split(b"\0")[:-1]:
            mode, oid, size, name = os.fsdecode(row).split(" ", 3)
            if not mode.startswith("100"):
                continue
            with contextlib.suppress(OSError):
                if name in filtered or str(os.lstat(self.repo.abs(name)).st_size) != size:
                    yield name, [mode, oid]

    def folder_modes(self, new: list[str]) -> dict[str, int]:
        """Unusual permissions of folders; Git does not know them."""
        try:
            info = os.stat(os.path.join(self.repo.gitdir, "index"))
            key = [info.st_size, info.st_mtime_ns]
        except OSError:
            key = []
        folders = self.old.get("\0folders")
        if not folders or folders[0] != key:
            names = os.fsdecode(self.repo.run("ls-files", "-z", "--cached").stdout).split("\0")
            folders = [key, sorted({f for d in {n.rpartition("/")[0] for n in names if "/" in n} for f in (d, *parents(d))})]
        self.cache["\0folders"] = folders
        modes = {}
        for folder in {*folders[1], *(f for d in {n.rpartition("/")[0] for n in new if "/" in n} for f in (d, *parents(d)))}:
            with contextlib.suppress(OSError):
                info = os.lstat(self.repo.abs(folder))
                if stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) not in (0o755, 0o775):
                    modes[folder] = stat.S_IMODE(info.st_mode)
        return modes

    def keep_staged(self, staged: dict[str, str]) -> None:
        """Staged content is in Git, but nothing there protects it from cleaning up."""
        if not self.write:
            return
        wanted = {o for p, o in staged.items() if not is_secret(p) and not self.store.has(o)}
        if wanted:
            out = self.repo.run("cat-file", "--batch-check", data="".join(o + "\n" for o in wanted).encode()).stdout
            for line in out.decode().splitlines():
                oid, kind, *size = line.split()
                if kind == "blob" and int(size[0]) <= min(MAX_FILE, self.budget):
                    data = self.repo.blob(oid)
                    if not holds_secret(data):
                        self.keep(oid, data)


class View:
    """Looks up any path in a state."""

    def __init__(self, repo: Repo, state: dict):
        self.state, self.entries = state, state["entries"]
        self.tree = repo.tree(state["head"])
        self.hidden = {**{p: "ignored by Git" for p in state["ignored"]}, **state["left"]}

    def wt(self, path: str):
        if path in self.entries:
            return self.entries[path][0]
        if path in self.tree:
            mode, oid = self.tree[path]
            if mode == "160000":
                return ["x", "a submodule", None]
            return ["l", oid] if mode == "120000" else ["f", oid, mode == "100755", None]
        for name in (path, *(p + "/" for p in (path, *parents(path)))):
            if name in self.hidden:
                return ["x", self.hidden[name], None]
        return None

    def idx(self, path: str):
        if path in self.entries:
            return self.entries[path][1]
        return list(self.tree[path]) if path in self.tree else None


def differing(a: View, b: View) -> list[str]:
    paths = set(a.entries) | set(b.entries)
    if a.tree is not b.tree:
        paths |= {p for p in set(a.tree) | set(b.tree) if a.tree.get(p) != b.tree.get(p)}
    return sorted(p for p in paths if not same(a.wt(p), b.wt(p)) or a.idx(p) != b.idx(p))


# --- Turns --------------------------------------------------------------------------

class Turn:
    """What happened between a save point and the one that closes it."""

    def __init__(self, saves: list[dict], first: dict):
        self.first, self.id, self.kind = first, first["id"], first["kind"]
        ends = [s for s in saves if s.get("of") == self.id]
        self.notes: list[str] = []
        self.last = ends[-1] if ends else None
        if self.last and self.last.get("late"):
            self.notes.append("The end was only recorded with the next message, so changes up to then are included, "
                              "also by you or a program.")
        elif self.kind == "turn" and len(ends) > 1:
            self.notes.append("The agent went on after its first stop; changes made in between are included.")
        self.repair = self.kind == "undo" and "complete" not in first
        if self.repair:
            self.notes.append("This undo was cut off halfway. Taking it back returns to how things were before it.")
        elif not ends:
            later = [s for s in saves if s["id"] > self.id and s["kind"] == "turn" and s["session"] == first["session"]]
            self.last = later[0] if later else None
            until = "the next message" if later else "now"
            self.notes.append(f"The end was not recorded, so everything changed until {until} is included, "
                              "also by you or a program.")
        self.steps = self._steps(saves) if self.kind == "turn" else []
        self.undone_by = next((s["id"] for s in reversed(saves) if s["kind"] == "undo" and s.get("target") == self.id
                               and s.get("complete")), None)


    def _steps(self, saves: list[dict]) -> list[tuple[dict | None, set[str]]]:
        """The save points up to the end (None: now), each with whoever else worked here since the one before."""
        steps, active, since = [], set(), set()
        final = {s["of"]: s["id"] for s in saves if s["kind"] == "end"}  # an agent may go on after its first stop
        for s in saves:
            if s["id"] > self.id and s.get("state"):
                steps.append((s, since))
                if self.last and s["id"] == self.last["id"]:
                    return steps
                since = set()
            mine, who = s["session"] == self.first["session"], s["session"]
            if s["kind"] == "blind" and mine:
                who = "an unsaved turn of this session" if s["id"] > self.id else ""
            elif s["kind"] == "undo":
                since.add("an undo")
                who = "" if "complete" in s else "an undo"
            elif s["kind"] == "idle":  # and that has ended
                active.discard(who)
                who = ""
            elif s["kind"] == "undone":
                active.discard("an undo")
                who = ""
            elif s["kind"] == "blind-end":
                active.discard(who)  # but it counts up to the next save point
                who = ""
            elif s["kind"] == "end":
                if s["id"] == final[s["of"]] and not s.get("busy"):  # busy: background work went on
                    active.discard(who)
                who = ""
            elif mine:
                who = ""
            if who:  # until its end is recorded, or for good
                active.add(who)
            since = set(active) if s["id"] == self.id else since | active
        return steps + [(None, since)]


def find_turn(saves: list[dict], wanted: int) -> Turn:
    for s in saves:
        if s["id"] == wanted and s["kind"] in ("turn", "undo"):
            return Turn(saves, s)
    raise Refused(f"no turn {wanted} in this folder", "it never was, or it was removed by age", "agentops undo list", code=3)


def cut_off(saves: list[dict]) -> int | None:
    """An undo that was killed halfway and not taken back yet."""
    settled = {s.get("target") for s in saves if s["kind"] == "undo" and "complete" in s}
    return next((s["id"] for s in reversed(saves) if s["kind"] == "undo" and "complete" not in s
                 and s["id"] not in settled), None)


def still_undone(saves: list[dict], turn: Turn) -> bool:
    if turn.undone_by is None:
        return False
    undo = next(s for s in saves if s["id"] == turn.undone_by)
    return not still_undone(saves, Turn(saves, undo))


# --- The plan -----------------------------------------------------------------------

class Plan:
    def __init__(self, repo: Repo, store: Store, turn: Turn, now_state: dict, only: list[str], leave: list[str]):
        self.repo, self.store, self.turn = repo, store, turn
        self.before = View(repo, store.state(turn.first))
        self.now = View(repo, now_state)
        after = View(repo, store.state(turn.last)) if turn.last else self.now
        self.wt: dict[str, tuple] = {}  # path -> (target, present)
        self.idx: dict[str, tuple] = {}
        self.stays: dict[str, str] = {}
        self.blocked: dict[str, str] = {}
        self.uncovered: dict[str, str] = {}
        self.already = 0
        self.notes = list(turn.notes)
        self._branch()

        def within(path: str, chosen: list[str]) -> bool:
            return any(c in (".", path) or path.startswith(c + "/") for c in chosen)

        paths = differing(self.before, after)
        if turn.repair:
            self.goal = store.state(turn.first, "goal")["entries"]
            paths = [p for p in paths if p in self.goal]
        for name in only + leave:
            if not any(within(p, [name]) for p in paths):
                raise Refused(f"turn {turn.id} did not change {show(name)}", fix=f"agentops undo turn {turn.id} --dry-run",
                              code=2)
        for path in paths:
            if (only and not within(path, only)) or within(path, leave):
                continue
            self._path(path, after)
        if not only:
            self._left_out(after)
        flagged = [p for p in os.fsdecode(repo.run("ls-files", "-v", "-z").stdout).split("\0")
                   if p and (p[0].islower() or p[0] == "S") and os.path.lexists(repo.abs(p[2:]))]
        if flagged:
            self.notes.append("Git was told not to watch these, so changes to them are not seen: "
                              + ", ".join(show(p[2:]) for p in flagged[:5]))
        for name in os.listdir(repo.top):
            if name.startswith(STAGE) and any(n.startswith(KEPT) for n in os.listdir(repo.abs(name))):
                self.notes.append(f"{name} holds a file that was edited during an undo. Move it out or delete the folder.")
        removing = {p for p, (_, present) in self.wt.items() if present}
        for path, (target, present) in self.wt.items():
            reason = self._in_the_way(path, target, present, removing)
            if reason:
                self.blocked[path] = reason
        named = [name for name in only if name != "."]
        for path, others in self._shared().items():
            if (path in self.wt or path in self.idx) and path not in self.blocked and not within(path, named):
                who = ", ".join(sorted(o if " " in o else short(o) for o in others))
                self.blocked[path] = f"{who} may also have worked here when this changed; --only PATH takes it back anyway"
        self._content()
        linked = [p for p, (_, present) in self.wt.items() if present and present[0] == "f"
                  and os.lstat(repo.abs(p)).st_nlink > 1]
        if linked:
            self.notes.append("Has a second name (hard link) that keeps the present content: "
                              + ", ".join(show(p) for p in linked[:5]))

    def _proven(self, edits: list, path: str, a: View, b: View) -> bool:
        """Whether the session's own edits between these save points lead from one content to the other without a gap."""
        was, now = a.wt(path), b.wt(path)
        if not edits or not now or now[0] != "f" or was and was[0] != "f" or a.idx(path) != b.idx(path):
            return False
        if not same([*now[:1], "", *now[2:]], [*was[:1], "", *was[2:]] if was else ["f", "", False, None]):
            return False  # its permissions changed as well
        content = {was[1] if was else ""}
        for _, before, after in edits:
            if before not in content:
                return False
            content = set(after)
        return now[1] in content

    def _shared(self) -> dict[str, set[str]]:
        """Paths that changed while another session's turn was open here, with those sessions."""
        found: dict[str, set[str]] = {}
        if not any(others for _, others in self.turn.steps):
            return found
        last, start, since = self.before, self.turn.first["time"], set()
        mine = touch.edits(self.turn.first["session"], self.repo.top, self.turn.id)
        for save, others in self.turn.steps:
            since |= others
            try:
                view = View(self.repo, self.store.state(save)) if save else self.now
            except Refused:
                continue  # without this save point the two stretches are one
            for path in differing(last, view) if since else []:
                if self._proven([e for e in mine.get(path, []) if start < e[0] <= (save["time"] if save else e[0])], path, last, view):
                    continue
                found.setdefault(path, set()).update(since)
            last, start, since = view, save["time"] if save else 0, set()
        return found

    def _branch(self) -> None:
        was, now = self.before.state, self.now.state
        if was["branch"] != now["branch"]:
            raise Refused(f"the folder is on {branch(now)} now, but was on {branch(was)} before the turn",
                          "undo never switches branches",
                          "" if was["branch"] == "(detached)" else f"git switch {was['branch']}, then try again")
        if was["head"] == now["head"]:
            return
        line = self.repo.run("merge-base", "--is-ancestor", was["head"], now["head"], check=False).returncode == 0
        if line:
            count = self.repo.run("rev-list", "--count", f"{was['head']}..{now['head']}").stdout.decode().strip()
            self.notes.append(f"{count} commit(s) made since stay. Files and staged state go back, "
                              "so `git status` will show the difference.")
        elif was["branch"] == "(detached)":
            raise Refused("another commit is checked out than before the turn", "undo never moves between commits",
                          f"git switch --detach {was['head'][:12]}, then try again")
        else:
            self.notes.append(f"The branch was moved or its commits rewritten; that stays. Before the turn it was at "
                              f"{was['head'][:12]}.")

    def _path(self, path: str, after: View) -> None:
        target, left_as, present = self.before.wt(path), after.wt(path), self.now.wt(path)
        if any(i and i[0] == "160000" for i in (self.before.idx(path), after.idx(path))):
            self.stays[path] = "a submodule; undo does not change which commit it is at"
            return
        if self.turn.repair and present and not same(present, self.goal[path][0]) and not same(present, target):
            self.blocked[path] = "changed again after the undo was cut off"
            return
        folder = next((p + "/" for p in parents(path) if p + "/" in self.before.state["left"]), "")
        if folder and target and target[0] == "x":
            return  # the whole folder is named instead
        if not same(target, left_as) and not same(target, present):
            if target and target[0] == "x":
                self.stays[path] = f"the earlier version was not saved ({target[1]})"
                return
            if present and present[0] == "x":
                if target is None:
                    self.stays[path] = f"stays: {present[1]}, so it could not be brought back again"
                else:
                    self.blocked[path] = f"the present file can't be saved first ({present[1]})"
                return
            if not same(present, left_as):
                self.blocked[path] = "changed again after the turn"
                return
            self.wt[path] = (target, present)
        elif not same(target, left_as):
            self.already += 1
        idx, idx_after, idx_now = self.before.idx(path), after.idx(path), self.now.idx(path)
        if idx != idx_after and idx != idx_now:
            if idx_now != idx_after:
                self.blocked[path] = "staged or committed differently after the turn"
            else:
                self.idx[path] = (idx, idx_now)

    def _left_out(self, after: View) -> None:
        was, then = self.before, after
        for name, reason in was.state["left"].items():
            if os.path.lexists(self.repo.abs(name.rstrip("/"))):
                self.uncovered[name] = f"{reason}; what changed inside is not known"
        for name, reason in {**then.hidden, **was.hidden}.items():
            exists = os.path.lexists(self.repo.abs(name.rstrip("/")))
            if name in was.hidden and name not in then.hidden and not exists:
                self.stays[name] = f"gone, and was never saved ({reason})"
            elif name in then.state["left"] and name not in was.hidden and exists:
                self.stays[name] = f"stays: {reason}"

    def _in_the_way(self, path: str, target, present, removing: set[str]) -> str:
        if target is None:
            return ""
        for folder in reversed(parents(path)):
            try:
                mode = os.lstat(self.repo.abs(folder)).st_mode
            except OSError:
                return ""
            if not stat.S_ISDIR(mode):
                return "" if folder in removing else f"{show(folder)} is in the way"
        full = self.repo.abs(path)
        if present or not os.path.lexists(full):
            return ""
        if os.path.isdir(full) and not os.path.islink(full):
            for base, folders, files in os.walk(full):
                for name in files + [f for f in folders if os.path.islink(os.path.join(base, f))]:
                    inside = os.path.relpath(os.path.join(base, name), self.repo.top)
                    if inside not in removing:
                        return f"a folder with {show(inside)} is in the way"
            return ""
        return "a file that Git ignores or that was not saved is in the way"

    def _content(self) -> None:
        need = {p: t[1] for p, (t, _) in self.wt.items() if t}
        need.update({p + "\0": i[1] for p, (i, _) in self.idx.items() if i and i[1]})
        missing = {o for o in need.values() if not self.store.has(o)}
        missing -= self.repo.present(missing)
        for path, oid in need.items():
            if oid in missing:
                self.blocked[path.rstrip("\0")] = "its earlier content is no longer on this computer"

    @property
    def empty(self) -> bool:
        return not self.wt and not self.idx

    def code(self) -> str:
        facts = [self.turn.id, self.now.state["head"], self.now.state["branch"], self.wt, self.idx, self.stays, self.blocked, self.uncovered]
        return hashlib.sha256(json.dumps(facts, sort_keys=True).encode()).hexdigest()[:8]

    def groups(self) -> list[tuple[str, dict[str, str]]]:
        put = {p: "" for p, (t, n) in self.wt.items() if t and n}
        back = {p: "" for p, (t, n) in self.wt.items() if t and not n}
        gone = {p: "" for p, (t, n) in self.wt.items() if not t}
        staged = {p: "" for p in self.idx if p not in self.wt}
        return [("Change back", put), ("Bring back", back), ("Remove", gone), ("Staged state only", staged),
                ("Can't be taken back", self.stays), ("Not covered", self.uncovered), ("Stops the undo", self.blocked)]

    @property
    def silent(self) -> bool:
        return self.empty and not (self.blocked or self.stays or self.uncovered)

    def render(self, everything: bool = False, alone: bool = True) -> str:
        first = self.turn.first
        what = f"Turn {self.turn.id}" if self.turn.kind == "turn" else f"Undo {self.turn.id} (of {first.get('target')})"
        lines = [show(self.repo.top)] if not alone else [f"{what}, session {short(first['session'])}, {ago(first['time'])}, in {show(self.repo.top)}", ""]
        for title, paths in self.groups():
            if not paths:
                continue
            lines.append(f"{title} ({len(paths)}):")
            limit = len(paths) if everything else 20
            for path, reason in sorted(paths.items())[:limit]:
                lines.append(f"  {show(path)}" + (f"  - {reason}" if reason else ""))
            if len(paths) > limit:
                lines.append(f"  … {len(paths) - limit} more (--all)")
        if self.empty and not self.blocked:
            lines.append("Nothing to change" + (" that was saved." if self.stays or self.uncovered
                                                 else ": the files are already as they were before."))
        if self.already:
            lines.append(f"Already as before: {self.already}")
        notes = self.notes + ([NOT_COVERED] if alone else [])
        return "\n".join(lines + [""] * bool(notes) + notes)

    def data(self) -> dict:
        names = ("change_back", "bring_back", "remove", "staged_only", "cannot_take_back", "not_covered", "stops")
        return {"schema": "agentops.undo-plan/v1", "turn": self.turn.id, "folder": self.repo.top, "confirm": self.code(),
                "notes": [*self.notes, NOT_COVERED],
                **{n: [{"path": p, **({"reason": r} if r else {})} for p, r in sorted(paths.items())]
                   for n, (_, paths) in zip(names, self.groups())}}


# --- Putting files back -------------------------------------------------------------

class IndexLock:
    """Git's own lock, so that no Git command changes the staged state meanwhile."""

    def __init__(self, repo: Repo, store: Store):
        self.repo, self.index = repo, os.path.join(repo.gitdir, "index")
        self.path, self.work = self.index + ".lock", self.index + ".agentops-undo"
        self.text = b"agentops undo " + os.fsencode(store.dir) + b"\n"

    def clear(self) -> None:
        """Remove a lock of ours. Whoever holds the store's lock knows that no undo is running."""
        with contextlib.suppress(OSError):
            with open(self.path, "rb") as handle:
                ours = handle.read(len(self.text) + 1) == self.text
            if ours:
                os.unlink(self.path)
        for path in (self.work, self.work + ".lock", self.work + ".new"):
            with contextlib.suppress(OSError):
                os.unlink(path)

    def __enter__(self):
        self.clear()
        new = self.work + ".new"  # complete before it appears, so that a kill never leaves a nameless lock
        try:
            with open(new, "wb") as handle:
                handle.write(self.text)
            os.link(new, self.path)
        except FileExistsError:
            raise Refused("another Git command is running here", "Git's index.lock exists",
                          "wait for it; if none is running, a crashed one left " + self.path, code=75) from None
        except BaseException:
            self.clear()
            raise
        finally:
            with contextlib.suppress(OSError):
                os.unlink(new)
        return self

    def prepare(self, changes: dict[str, tuple], store: Store) -> None:
        if not changes:
            return
        # With its time: Git compares it with file times to notice edits in the same second.
        shutil.copy2(self.index, self.work)
        oids = {i[1] for i, _ in changes.values() if i and i[1]}
        for oid in oids - self.repo.present(oids):
            self.repo.run("hash-object", "-w", "--no-filters", "--stdin", data=store.get(self.repo, oid))
        zero = "0" * hashlib.new(self.repo.algo).digest_size * 2
        rows = [f"0 {zero}\t{p}" for p in changes]
        rows += [f"{i[0]} {i[1]}\t{p}" for p, (i, _) in changes.items() if i and i[1]]
        self.repo.run("update-index", "-z", "--index-info", index=self.work,
                      data=b"".join(os.fsencode(r) + b"\0" for r in rows))

    def finish(self, changes: dict[str, tuple]) -> None:
        if not changes:
            return
        added = [p for p, (i, _) in changes.items() if i and not i[1]]
        if added:
            self.repo.run("--literal-pathspecs", "add", "-N", "-f", "--pathspec-from-file=-", "--pathspec-file-nul",
                          index=self.work, data=b"".join(os.fsencode(p) + b"\0" for p in added))
        os.replace(self.work, self.index)

    def __exit__(self, *_):
        self.clear()


class Exchange:
    """Swaps files so that any failure puts everything back.

    New versions are written first, next to nothing. Then each present file is moved
    aside, compared with what the fresh save point holds, and replaced without
    overwriting. Nothing is deleted before all of that has worked.
    """

    def __init__(self, plan: Plan):
        self.plan, self.repo, self.store = plan, plan.repo, plan.store
        self.modes = plan.before.state.get("folders", {})
        self.stage = tempfile.mkdtemp(prefix=STAGE, dir=self.repo.top)
        self.edited: list[str] = []
        self.done: list[tuple] = []

    def ready(self) -> None:
        with open(os.path.join(self.stage, ".gitignore"), "w") as handle:
            handle.write("*\n")
        mask = os.umask(0)
        os.umask(mask)
        for number, (path, (target, present)) in enumerate(self.plan.wt.items()):
            if target is None:
                continue
            data, new = self.store.get(self.repo, target[1]), self._new(number)
            if target[0] == "l":
                os.symlink(data, os.fsencode(new))
                continue
            perm = target[3]
            if perm is None:  # Git records only the executable bit
                perm = 0o666 & ~mask
                if present and present[0] == "f":
                    perm = stat.S_IMODE(os.lstat(self.repo.abs(path)).st_mode) & 0o666
                perm |= (perm & 0o444) >> 2 if target[2] else 0
            with open(new, "xb") as handle:
                handle.write(data)
                os.fchmod(handle.fileno(), perm)

    def _new(self, number: int) -> str:
        return os.path.join(self.stage, f"new-{number}")

    def swap(self) -> None:
        for number, (path, (_, present)) in enumerate(self.plan.wt.items()):
            if present:
                full, aside = self.repo.abs(path), os.path.join(self.stage, f"old-{number}")
                self.done.append(("moved", full, aside))  # noted first: a signal may come in between
                os.rename(full, aside)
                self._check(path, aside, present)
        for number, (path, (target, _)) in enumerate(self.plan.wt.items()):
            if target is None:
                continue
            full, new = self.repo.abs(path), self._new(number)
            for name in reversed(parents(path)):
                folder = self.repo.abs(name)
                if not os.path.lexists(folder):
                    self.done.append(("folder", folder, None))
                    os.mkdir(folder, 0o700 if name in self.modes else 0o777)
                    if name in self.modes:
                        os.chmod(folder, self.modes[name])
                elif os.path.islink(folder) or not os.path.isdir(folder):
                    raise Refused(f"{show(path)}: something appeared in the way")
            if os.path.isdir(full) and not os.path.islink(full):
                for base, _, _ in os.walk(full, topdown=False):
                    self.done.append(("emptied", base, stat.S_IMODE(os.lstat(base).st_mode)))
                    os.rmdir(base)
            self.done.append(("placed", full, (os.lstat(new).st_ino, target[1])))
            try:
                os.link(new, full, follow_symlinks=False)
            except FileExistsError:
                raise Refused(f"{show(path)} appeared during the undo") from None
            except OSError:  # a file system without hard links
                if os.path.lexists(full):
                    raise Refused(f"{show(path)} appeared during the undo") from None
                os.rename(new, full)

    def _check(self, path: str, aside: str, present) -> None:
        """What was moved aside must be exactly what can be brought back."""
        if os.path.islink(aside):
            data, kind = os.fsencode(os.readlink(aside)), "l"
        elif os.path.isfile(aside):
            with open(aside, "rb") as handle:
                data, kind = handle.read(), "f"
        else:
            raise Refused(f"{show(path)} changed during the undo")
        if kind != present[0] or self.repo.oid(data) != present[1]:
            raise Refused(f"{show(path)} changed during the undo, or Git was told not to watch it")
        if not is_secret(path) and not holds_secret(data):
            self.store.put(present[1], data)

    def back(self) -> bool:
        """Undo a half-done exchange. False when something had to stay in the stage folder."""
        clean = True
        for what, full, extra in reversed(self.done):
            try:
                if what == "placed" and os.lstat(full).st_ino == extra[0]:
                    self._withdraw(full, extra[1])
                elif what == "folder":
                    os.rmdir(full)
                elif what == "emptied":
                    os.mkdir(full)
                    os.chmod(full, extra)
                elif what == "moved" and os.path.lexists(extra):
                    if os.path.lexists(full):
                        clean = False
                    else:
                        os.rename(extra, full)
            except OSError:
                clean = clean and what != "moved"
        if clean and not self.edited:
            shutil.rmtree(self.stage, ignore_errors=True)
        return clean

    def _withdraw(self, full: str, oid: str) -> None:
        """Take a restored file away again, but keep it if somebody has edited it already."""
        aside = os.path.join(self.stage, f"{KEPT}{len(self.edited)}-{os.path.basename(full)}"[:200])
        os.rename(full, aside)
        data = os.fsencode(os.readlink(aside)) if os.path.islink(aside) else Path(aside).read_bytes()
        if self.repo.oid(data) == oid:
            os.unlink(aside)
        else:
            self.edited.append(aside)

    def tidy(self) -> None:
        """Remove folders the turn made and that are empty now."""
        known = self.plan.before.state["dirs"]
        for path, (target, _) in self.plan.wt.items():
            if target is None:
                for folder in parents(path):
                    if any(os.path.islink(self.repo.abs(f)) for f in (folder, *parents(folder))):
                        break  # a link that came back; what it leads to is not ours
                    if any((folder + "/").startswith(d) for d in known):
                        break
                    try:
                        os.rmdir(self.repo.abs(folder))
                    except OSError:
                        break
        shutil.rmtree(self.stage, ignore_errors=True)


@contextlib.contextmanager
def signals(handler):
    """Handle the usual stop signals this way for a while."""
    before = {n: signal.signal(n, handler) for n in STOP_SIGNALS}
    try:
        yield
    finally:
        for number, old in before.items():
            signal.signal(number, old)


def apply(repo: Repo, store: Store, turn: Turn, only: list[str], leave: list[str], code: str):
    """Make a save point of the present, check the plan again, exchange the files.

    Returns the plan, the record of the undo (None: the folder differs from the preview) and
    what went wrong after the files were back. Until the index is replaced, any failure
    returns everything; from then on the undo counts as done, and signals wait.
    """
    trouble = ""
    with IndexLock(repo, store) as index:
        now = Scanner(repo, store, write=True).scan()
        plan = Plan(repo, store, turn, now, only, leave)
        if plan.code() != code:
            return plan, None, ""
        view, number, exchange = plan.now, store.next(), None
        goal = {"entries": {p: [plan.wt[p][0] if p in plan.wt else view.wt(p),
                                plan.idx[p][0] if p in plan.idx else view.idx(p)] for p in {*plan.wt, *plan.idx}}}
        try:
            record = store.save(now, goal, full=not only and not leave, kind="undo",
                                session=turn.first["session"], target=turn.id)
            index.prepare(plan.idx, store)
            exchange = Exchange(plan)
            exchange.ready()
            os.sync()
            exchange.swap()
            ignore_signals()
            index.finish(plan.idx)
        except BaseException as exc:
            ignore_signals()
            if exchange and not exchange.back():
                raise Refused("the undo stopped halfway and could not put everything back",
                              f"{exc}. The files that were moved aside are in {exchange.stage}",
                              f"agentops undo turn {number}   # returns to the state before this undo", code=1) from exc
            store.drop(number)
            why = str(exc) or type(exc).__name__
            if exchange and exchange.edited:
                why += f". A restored file was edited meanwhile; that version is in {', '.join(exchange.edited)}"
            elif isinstance(exc, Refused):
                raise
            raise Refused("the undo failed; every file is back where it was", why, code=1) from exc
        try:
            store.close(record)
            exchange.tidy()
        except OSError as exc:
            trouble = str(exc)
    try:
        store.save(Scanner(repo, store, write=True).scan(), kind="undone", of=record["id"], session=record["session"])
    except (Refused, OSError) as exc:
        trouble = trouble or str(exc)
    return plan, record, trouble


def ignore_signals() -> None:
    for number in STOP_SIGNALS:
        signal.signal(number, signal.SIG_IGN)


def clear_stages(repo: Repo, store: Store) -> None:
    """Remove what a cut-off undo left behind, if all of it is saved."""
    for name in os.listdir(repo.top):
        stage = repo.abs(name)
        if not name.startswith(STAGE) or os.path.islink(stage):
            continue
        with contextlib.suppress(OSError):
            for old in Path(stage).iterdir():
                if old.name.startswith("new-") or old.name == ".gitignore":
                    continue
                oid = repo.oid(os.fsencode(os.readlink(old)) if old.is_symlink() else old.read_bytes())
                if not store.has(oid) and not repo.present([oid]):
                    break
            else:
                shutil.rmtree(stage)


def settle(repo: Repo, store: Store) -> int | None:
    """Clean up after an undo that was killed. Returns its number when files are still half exchanged."""
    IndexLock(repo, store).clear()
    number = cut_off(store.saves())
    if number is None:
        clear_stages(repo, store)
        return None
    record = next(s for s in store.saves() if s["id"] == number)
    now = View(repo, Scanner(repo, store, write=False).scan())
    before, goal = View(repo, store.state(record)), store.state(record, "goal")["entries"]
    if all(same(now.wt(p), before.wt(p)) and now.idx(p) == before.idx(p) for p in goal):
        store.drop(number)  # it had not begun
    elif all(same(now.wt(p), wt) and now.idx(p) == idx for p, (wt, idx) in goal.items()):
        store.close(record)  # it had finished
    else:
        return number
    return settle(repo, store)


# --- Words --------------------------------------------------------------------------

def show(path: str) -> str:
    """A name on one line, without anything a terminal would act on."""
    return path if path.isprintable() else json.dumps(path)


def short(session: str) -> str:
    return show(session[:8])


def branch(state: dict) -> str:
    return "no branch" if state["branch"] == "(detached)" else f"branch {show(state['branch'])}"


def ago(when: float) -> str:
    seconds = max(0, time.time() - when)
    for size, unit in ((86400, "d"), (3600, "h"), (60, "min")):
        if seconds >= size:
            return f"{int(seconds // size)} {unit} ago"
    return "just now"


def iso(when: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(when))


# --- Commands -----------------------------------------------------------------------

def save_points(work: list[tuple], session: str, key: str, paused: list[str], stop: float) -> list[dict]:
    """Do the hook's jobs, several folders at the same time, until `stop` on the monotonic clock."""
    if len(work) == 1:
        return [save_point(*work[0], session, key, paused, stop)]
    results: list[dict] = [{"late": "wait"} for _ in work]
    waiting, running = list(enumerate(work)), {}
    while waiting or running:
        while waiting and len(running) < 16:
            number, job = waiting.pop(0)
            readable, writable = os.pipe()
            child = os.fork()
            if not child:
                try:
                    os.write(writable, json.dumps(save_point(*job, session, key, paused, stop)).encode())
                finally:
                    os._exit(0)
            os.close(writable)
            running[readable] = number, child
        for readable in select.select(list(running), [], [])[0]:
            number, child = running.pop(readable)
            with os.fdopen(readable, "rb") as handle:
                raw = handle.read()
            os.waitpid(child, 0)
            results[number] = json.loads(raw) if raw else {"problem": "saving failed"}
    return results


def save_point(kind: str, top: str, number: int | None, more: dict, session: str, key: str, paused: list[str], stop: float) -> dict:
    """One save point: before a turn touches this folder, or at the turn's end."""
    begins, result, store, queued = kind == "turn", {}, Store(top), False
    if kind == "end" and not number or kind == "idle" and top in paused:
        if not more.get("busy"):
            touch.mark(top, session, kind="blind-end")
        return {}
    try:
        if top not in paused:
            with touch.until(stop):
                repo = Repo(top)
                queued = True
                with store.locked():
                    queued = False
                    IndexLock(repo, store).clear()
                    if shutil.disk_usage(store.dir).free < MIN_FREE:
                        raise Refused("the disk is almost full")
                    if more.get("instead"):
                        store.drop(more.pop("instead"))
                    fields = {"key": key} if begins else {"of": number} if number else {}
                    state = Scanner(repo, store, write=True).scan()
                    return {"id": store.save(state, kind=kind, session=session, **fields, **more)["id"]}
    except Refused as exc:
        result = {"problem": str(exc)}
    except touch.TooSlow:
        result = {"late": "wait" if queued else "slow"}
    except Exception as exc:  # the turn matters more than its save point
        result = {"problem": getattr(exc, "strerror", None) or type(exc).__name__}
    if begins:
        touch.mark(top, session)
    return result


def here() -> Repo | None:
    try:
        return Repo(os.getcwd())
    except Refused as exc:
        if "not a Git" in str(exc):
            return None
        raise


def sessions(wanted: str | None) -> list[dict]:
    found = [touch.load(str(p)) for p in store_root().glob("sessions/*.json")]
    return [d for d in found if d.get("session") and d["session"].startswith(wanted or "")]


def reference(data: dict, turn: dict) -> str:
    return f"{data['session'][:8]}:{turn['n']}"


def taken_back(turn: dict) -> bool:
    """Whether every folder of a session's turn is back as it was."""
    numbers = [(top, n) for top, n in turn["folders"].items() if n]
    for top, number in numbers:
        saves = Store(top).history()
        first = next((s for s in saves if s["id"] == number), None)
        if first is None or not still_undone(saves, Turn(saves, first)):
            return False
    return bool(numbers)


class Look:
    """Counts what a turn changed; reads each folder's present state at most once."""

    def __init__(self):
        self.now: dict[str, View] = {}

    def files(self, top: str, number: int | None) -> int | None:
        try:
            repo, store = Repo(top), Store(top)
            turn = find_turn(store.history(), number or 0)
            if turn.last is None and top not in self.now:
                self.now[top] = View(repo, Scanner(repo, store, write=False).scan())
            last = View(repo, store.state(turn.last)) if turn.last else self.now[top]
            return len(differing(View(repo, store.state(turn.first)), last))
        except (Refused, OSError):
            return None


def cmd_list(args) -> int:
    repo, look = None if args.everywhere else here(), Look()
    if repo:
        saves = Store(repo.top).history()
        starts = [s for s in saves if s["kind"] in ("turn", "undo") and s["session"].startswith(args.session or "")][::-1]
        shown = starts if args.all else starts[:args.limit]
        rows = []
        for first in shown:
            turn = Turn(saves, first)
            rows.append({"id": turn.id, "kind": turn.kind, "target": first.get("target"), "time": first["time"],
                         "session": first["session"], "files": look.files(repo.top, turn.id), "end_recorded": bool(turn.last),
                         "taken_back_by": turn.undone_by if still_undone(saves, turn) else None})
    else:
        starts = sorted(((t["time"], d, t) for d in sessions(args.session) for t in d["turns"] if t["folders"]),
                        key=lambda row: -row[0])
        shown = starts if args.all else starts[:args.limit]
        rows = []
        for when, data, turn in shown:
            counts = {top: look.files(top, number) for top, number in turn["folders"].items()}
            rows.append({"id": reference(data, turn), "kind": "undo" if turn.get("undo_of") else "turn",
                         "target": turn.get("undo_of"), "time": when, "session": data["session"],
                         "files": None if None in counts.values() else sum(counts.values()), "folders": counts,
                         "taken_back": taken_back(turn)})
    hidden = len(starts) - len(shown)
    if args.json:
        print(json.dumps({"schema": "agentops.undo-list/v1", "folder": repo.top if repo else None,
                          "turns": [{**r, "time": iso(r["time"])} for r in rows], "hidden": hidden}))
        return 0
    if not rows:
        print(f"No turn is recorded {'in this folder' if repo else 'here'}. Save points come from the hooks: docs/runbooks/undo.md")
        return 0
    wide = 5 if repo else 12
    print(f"{'ID':>{wide}}  {'WHEN':<12} {'SESSION':<9} {'FILES':>5}  WHAT")
    for r in rows:
        what = "turn" if r["kind"] == "turn" else f"undo of {r['target']}"
        if r.get("taken_back_by") or r.get("taken_back"):
            what += ", taken back" + (f" by {r['taken_back_by']}" if repo else "")
        if not repo:
            named = [show(os.path.basename(top)) + ("" if count else " (?)" if count is None else " (unchanged)")
                     for top, count in r["folders"].items()]
            what += " in " + ", ".join(named[:4]) + (f" and {len(named) - 4} more" if len(named) > 4 else "")
        files = "?" if r["files"] is None else r["files"]
        print(f"{r['id']:>{wide}}  {ago(r['time']):<12} {short(r['session']):<9} {files:>5}  {what}")
    if hidden:
        print(f"… {hidden} older ones hidden (--all)")
    print("next: agentops undo turn ID")
    return 0


class Job:
    """One turn to take back: in one folder, or a session's turn in all its folders."""

    def __init__(self, folders: dict[str, int | None], data: dict | None = None, turn: dict | None = None):
        self.folders, self.data, self.turn = folders, data, turn
        self.name = reference(data, turn) if data else str(next(iter(folders.values())))
        self.plans: list[Plan] = []
        self.chosen: dict[str, tuple[list[str], list[str]]] = {}

    def prepare(self, only: list[str], leave: list[str]) -> None:
        self.unsaved = [top for top, number in self.folders.items() if not number]
        self.earlier = self._earlier() if self.data else {}
        for top, number in self.folders.items():
            mine, not_mine = self._inside(top, only), self._inside(top, leave)
            if not number or (self.data and (only and not mine or "." in not_mine)):
                continue
            self.chosen[top] = mine, not_mine
            try:
                self.plans.append(self._plan(top, number, mine, not_mine))
            except Refused as exc:
                if self.data:
                    raise Refused(f"{show(top)}: {exc}", exc.why, exc.fix or f"leave it out with --except {shlex.quote(top)}",
                                  exc.code) from None
                raise

    def _earlier(self) -> dict[str, list[str]]:
        """Folders that an undo took back before, under the command that brings them back."""
        found: dict[str, list[str]] = {}
        for top, number in self.folders.items():
            saves = Store(top).history()
            first = next((s for s in saves if s["id"] == number), None)
            turn = Turn(saves, first) if first else None
            if turn and still_undone(saves, turn):
                whole = next((t for t in self.data["turns"] if t.get("undo_of") and t["folders"].get(top) == turn.undone_by), None)
                command = (f"agentops undo turn {reference(self.data, whole)}" if whole
                           else f"cd {shlex.quote(top)} && agentops undo turn {turn.undone_by}")
                found.setdefault(command, []).append(top)
        return found

    def _inside(self, top: str, paths: list[str]) -> list[str]:
        """Chosen paths relative to this folder; those of other folders only count when it is alone."""
        found = []
        for path in paths:
            full = os.path.normpath(os.path.join(os.path.realpath(os.getcwd()), path))
            inner = os.path.relpath(full, os.path.realpath(top))
            if not inner.startswith("../") and inner != ".." or not self.data:
                found.append(inner)
            elif (os.path.realpath(top) + "/").startswith(full + "/"):
                found.append(".")
        return found

    def _plan(self, top: str, number: int, only: list[str], leave: list[str]) -> Plan:
        repo, store = Repo(top), Store(top)
        if not store.dir.exists():
            find_turn([], number)
        with store.locked():
            broken = settle(repo, store)
            if broken and (self.data or number != broken):
                raise Refused("an earlier undo was cut off halfway", "some files may be missing until it is taken back",
                              ("" if here() and here().top == repo.top else f"cd {shlex.quote(top)} && ")
                              + f"agentops undo turn {broken}")
            saves = store.history()
            turn = find_turn(saves, number)
            plan = Plan(repo, store, turn, Scanner(repo, store, write=False).scan(), only, leave)
        missed = [s for s in saves if s["kind"] == "blind" and s["id"] > (turn.last or turn.first)["id"]]
        if missed and not self.data:
            plan.notes.append(f"{len(missed)} later turn(s) could not be saved here and can't be taken back, the last one "
                              f"{ago(missed[-1]['time'])}.")
        if not self.data:
            for data in sessions(turn.first["session"]):
                for t in data["turns"]:
                    if t["folders"].get(top) == number and len(t["folders"]) > 1:
                        plan.notes.append(f"This turn also worked in {len(t['folders']) - 1} other folder(s): "
                                          f"`agentops undo turn {reference(data, t)}` takes back all.")
                    if t["folders"].get(top) == number and touch.shortfall(t):
                        plan.notes.append(f"Not saved in time: {touch.shortfall(t)}.")
        return plan

    @property
    def blocked(self) -> int:
        return sum(len(p.blocked) for p in self.plans)

    @property
    def empty(self) -> bool:
        return all(p.empty for p in self.plans)

    def code(self) -> str:
        if not self.data:
            return self.plans[0].code()
        return hashlib.sha256("".join(p.repo.top + p.code() for p in self.plans).encode(errors="surrogateescape")).hexdigest()[:8]

    def show(self, args) -> None:
        if not self.data:
            print(json.dumps(self.plans[0].data()) if args.json else self.plans[0].render(args.all))
        elif args.json:
            print(json.dumps({"schema": "agentops.undo-group/v1", "turn": self.name, "confirm": self.code(),
                              "folders": [p.data() for p in self.plans], "not_saved": self.unsaved,
                              "not_saved_in_time": touch.shortfall(self.turn), "earlier": self.earlier}))
        else:
            what = f"Undo {self.name} (of {self.turn['undo_of']})" if self.turn.get("undo_of") else f"Turn {self.name}"
            print(f"{what}, {ago(self.turn['time'])}, {len(self.folders)} folder(s)\n")
            for plan in self.plans:
                if not plan.silent:
                    print(plan.render(args.all, alone=False) + "\n")
            for title, tops in (("Nothing to change in", [p.repo.top for p in self.plans if p.silent]),
                                ("Could not be saved, so not covered", self.unsaved)):
                if tops:
                    print(f"{title}: {', '.join(show(t) for t in tops)}")
            if touch.shortfall(self.turn):
                print(f"Not saved in time: {touch.shortfall(self.turn)}")
            self.say_earlier()
            print(NOT_COVERED)

    def say_earlier(self) -> None:
        for command, tops in self.earlier.items():
            print(f"Taken back earlier: {', '.join(show(t) for t in tops)}\n  {command}   # brings that back")

    def apply(self) -> tuple[list[tuple[Plan, dict, str]], tuple[Plan, Refused | None] | None]:
        """Folder by folder. Stops at the first that fails; what is done before stays done."""
        done: list[tuple[Plan, dict, str]] = []
        for old in self.plans:
            if old.empty:
                continue
            try:
                with old.store.locked():
                    plan, record, trouble = apply(old.repo, old.store, old.turn, *self.chosen[old.repo.top], old.code())
                    if record:
                        done.append((plan, record, trouble))
                        with contextlib.suppress(OSError, Refused):
                            clear_stages(old.repo, old.store)
            except Refused as exc:
                return done, (old, exc)
            except OSError as exc:
                return done, (old, Refused(exc.strerror or str(exc), code=1))
            if not record:
                return done, (plan, None)
        return done, None

    def note(self, done: list[tuple]) -> str:
        """Enter a session-wide undo in the session's list, so that it can be taken back as one."""
        path = touch.session_path(self.data["session"])
        with touch.locked(path):
            data = touch.load(path)
            turn = touch.add_turn(data, undo_of=self.turn["n"])
            turn["folders"] = {plan.repo.top: record["id"] for plan, record, _ in done}
            touch.write(path, data)
        return reference(data, turn)


def jobs(args):
    """The turn that was asked for, or the candidates for "the latest", newest first."""
    wanted = args.id or ""
    if wanted.isdigit():
        yield Job({Repo(os.getcwd()).top: int(wanted)})
        return
    if wanted:
        session, _, number = wanted.rpartition(":")
        if not session or not number.isdigit():
            raise Refused(f"{show(wanted)} is not a turn", fix="agentops undo list", code=2)
        found = [(d, t) for d in sessions(session) for t in d["turns"] if t["n"] == int(number) and t["folders"]]
        if len(found) != 1:
            raise Refused(f"no turn {show(wanted)}" if not found else f"{show(wanted)} fits several sessions",
                          fix="agentops undo list --everywhere", code=3)
        yield Job(dict(found[0][1]["folders"]), *found[0])
        return
    repo = here()
    if repo:
        saves = Store(repo.top).history()
        for first in reversed(saves):
            if first["kind"] == "turn" and first["session"].startswith(args.session or "") \
                    and not still_undone(saves, Turn(saves, first)):
                yield Job({repo.top: first["id"]})
        return
    for _, _, data, turn in sorted(((-t["time"], n, d, t) for n, d in enumerate(sessions(args.session)) for t in d["turns"]
                                    if t["folders"] and not t.get("undo_of")), key=lambda row: row[:2]):
        if not taken_back(turn):
            yield Job(dict(turn["folders"]), data, turn)


def cmd_turn(args) -> int:
    job = None
    for job in jobs(args):
        job.prepare(args.only, args.leave)
        if args.id or job.blocked or not job.empty:
            break  # "the latest" means the latest that changed something
    if job is None:
        missed = [s for s in Store(here().top).history() if s["kind"] == "blind"] if here() else []
        if missed:
            raise Refused(f"no turn could be saved in this folder; the last try was {ago(missed[-1]['time'])}", code=3)
        raise Refused("no turn is recorded " + ("in this folder" if here() else "here"),
                      "save points come from the hooks, and only from now on", "see docs/runbooks/undo.md for the setting", code=3)
    if not job.plans:
        raise Refused(f"no folder of turn {job.name} is left to take back",
                      "not saved: " + ", ".join(show(t) for t in job.unsaved) if job.unsaved else "", code=3)
    if not args.confirm or job.blocked or job.empty:
        job.show(args)
    if job.blocked:
        args.json = False  # the plan already says it
        raise Refused("nothing was changed: " + ("something stops this undo" if job.blocked == 1
                                                 else f"{job.blocked} things stop this undo"),
                      fix="take back later turns first, or leave files out with --except PATH")
    if job.empty or args.dry_run:
        return 0
    code = args.confirm
    if not code:
        if args.json or not (sys.stdin.isatty() and sys.stdout.isatty()):
            if not args.json:
                chosen = "".join(f" {flag} {shlex.quote(p)}" for flag, given in (("--only", args.only), ("--except", args.leave))
                                 for p in given)
                print(f"\nnext: agentops undo turn {job.name}{chosen} --confirm {job.code()}")
            return 0
        if input("\nPut the files back? This can be undone. [y/N] ").strip().lower() not in ("y", "yes"):
            print("Nothing was changed.")
            return 0
        code = job.code()
    if code != job.code():
        job.show(args)
        args.json = False
        raise Refused("nothing was changed: the folder is not as it was at the preview",
                      fix=f"read the new preview above, then use --confirm {job.code()}")

    def stop(*_):
        raise KeyboardInterrupt

    with signals(stop):
        done, failed = job.apply()
        args.done = bool(done)
        number = str(done[0][1]["id"]) if done else ""
        if done and job.data:
            try:
                number = job.note(done)
            except OSError:
                number = ""
        if done:
            report(args, job, done, number)
    prune_soon()
    if failed:
        plan, exc = failed
        exc = exc or Refused("the folder is not as it was at the preview", code=5)
        if not done:
            if not exc.args[0].startswith(("the undo", "nothing")):
                exc = Refused(f"nothing was changed: {exc}", exc.why, exc.fix or f"agentops undo turn {job.name}", exc.code)
            raise exc
        args.json = False
        raise Refused(f"not taken back in {show(plan.repo.top)}: {exc}", exc.why,
                      exc.fix or f"agentops undo turn {job.name}   # again, for the rest", 1)
    return 0


def report(args, job: Job, done: list[tuple], number: str) -> None:
    files, stays = sum(len(p.wt) for p, _, _ in done), [s for p in job.plans for s in p.stays]
    if args.json:
        print(json.dumps({"schema": "agentops.undo-receipt/v1", "files": files,
                          "turn": job.name if job.data else int(job.name), "undo": number if job.data else int(number),
                          "staged": sum(len(p.idx) for p, _, _ in done), "cannot_take_back": sorted(stays),
                          "folders": {p.repo.top: r["id"] for p, r, _ in done}, "earlier": job.earlier if job.data else {}, "trouble": [t for _, _, t in done if t]}))
        return
    kind = "undo" if done[0][0].turn.kind == "undo" else "turn"
    where = f" in {len(done)} folder(s)" if job.data else ""
    print(f"● took back {kind} {job.name}{where}: {files} file(s) put back" + (f", {len(stays)} could not be" if stays else ""))
    if job.data:
        print("  " + ", ".join(show(p.repo.top) for p, _, _ in done))
    for plan, _, trouble in done:
        if trouble:
            print(f"The files in {show(plan.repo.top)} are back, but recording the end failed: {trouble}")
    if number:
        print(f"next: agentops undo turn {number}   # brings the changes back")
    else:
        for plan, record, _ in done:
            print(f"next: cd {shlex.quote(plan.repo.top)} && agentops undo turn {record['id']}   # brings the changes back")
    if job.data:
        job.say_earlier()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agentops undo", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", metavar="{list,turn,switch,prune,hook}")
    p = sub.add_parser("list", aliases=["ls"], help="turns in this folder that can be taken back")
    p.add_argument("--session", help="only this session (the first characters are enough)")
    p.add_argument("--everywhere", action="store_true", help="turns of sessions with all their folders, also inside a repository")
    p.add_argument("--limit", type=int, default=10)
    p.add_argument("--all", action="store_true")
    p.add_argument("--json", action="store_true")
    p.set_defaults(run=cmd_list)
    p = sub.add_parser("turn", help="put files back as they were before a turn (changes files, after a preview)")
    p.add_argument("id", nargs="?", help="number or SESSION:N from the list; default: the latest turn that changed something")
    p.add_argument("--session", help="the latest turn of this session (the first characters are enough)")
    p.add_argument("--only", action="append", default=[], metavar="PATH", help="only this file or folder (repeatable)")
    p.add_argument("--except", dest="leave", action="append", default=[], metavar="PATH", help="leave this one as it is (repeatable)")
    p.add_argument("--dry-run", action="store_true", help="only show the preview")
    p.add_argument("--confirm", metavar="CODE", help="the code of the preview; stops if anything changed since")
    p.add_argument("--all", action="store_true", help="name every file in the preview")
    p.add_argument("--json", action="store_true")
    p.set_defaults(run=cmd_turn)
    p = sub.add_parser("switch", help="switch the hooks that save turns on or off, for Claude Code and Codex")
    p.add_argument("action", choices=("on", "off", "status", "check"),
                   help="check: like status, and ends with 0 when they are on and 10 when not")
    p.add_argument("--tool", choices=("claude", "codex"), help="only this one")
    p.add_argument("--dry-run", action="store_true", help="only show what would change")
    p.add_argument("--checkout", help="the lasting agentops folder that the hooks start from (default: where `agentops` leads)")
    p.set_defaults(run=lambda args: __import__("turn_undo.switch", fromlist=["run"]).run(args))
    p = sub.add_parser("prune", help="remove old save points of all folders now (happens by itself)")
    p.set_defaults(run=lambda _args: prune_all() or 0)
    p = sub.add_parser("hook", help="one hook event on stdin; scripts/turn_undo/hook.py does the same and starts faster")
    p.set_defaults(run=lambda _args: touch.main())
    args = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="surrogateescape")  # file names need not be UTF-8
    if not args.command:
        parser.print_help()
        return 0
    try:
        return args.run(args)
    except Refused as exc:
        problem = exc
    except OSError as exc:
        problem = Refused(exc.strerror or str(exc), str(exc.filename or ""), code=1)
    except (KeyboardInterrupt, EOFError):
        if getattr(args, "done", False):
            return 0
        problem = Refused("stopped; nothing was changed", code=1)
    if getattr(args, "json", False):
        print(json.dumps({"schema": "agentops.error/v1", "error": {"code": problem.code, "message": str(problem), "fix": problem.fix}}))
    print(f"error: {problem}", file=sys.stderr)
    for label, text in (("why", problem.why), ("fix", problem.fix)):
        if text:
            print(f"  {label}: {text}", file=sys.stderr)
    return problem.code


if __name__ == "__main__":
    raise SystemExit(main())
