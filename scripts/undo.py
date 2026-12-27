#!/usr/bin/env python3
"""Take back the file changes of one agent turn, shell commands included: `agentops undo`.

  agentops undo list               turns in this folder that can be taken back
  agentops undo turn [ID]          show what would change, ask, then put the files back
  agentops undo hook               save point from a Claude Code or Codex hook (JSON on stdin)

Two hooks record the folder before a turn and after it. Taking a turn back changes only
the files that differ between the two, and only while they are still as the turn left
them; a file that somebody changed later stops the whole undo with the reason. An undo is
recorded the same way, so it can be taken back too.

Git's history, branches, stash and remotes are never changed. Ignored files, files that
look like secrets, files over 10 MB and nested repositories are never copied, so they are
not covered. Save points are plain files under ~/.local/state/agentops/undo (or
$XDG_STATE_HOME; $AGENTOPS_UNDO_HOME overrides both), readable by this login only.

Exit status: 0 done or nothing to do, 1 failed (nothing changed), 2 usage, 3 no such
turn, 5 refused or changed since the preview, 75 another save or undo is running.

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

MAX_FILE = 10 * 1024 * 1024  # a larger file is left out
MAX_NEW = 100 * 1024 * 1024  # bytes one save point may add
MAX_FOLDER_FILES = 1000  # new files in one folder before the folder is left out
MAX_NEW_FILES = 5000  # new files in all
MIN_FREE = 200 * 1024 * 1024
HOOK_SECONDS = 5
TURN_DAYS, TURN_MAX = 7, 200
UNDO_DAYS, UNDO_MAX = 30, 100
STORE_MAX = 1024 * 1024 * 1024
PRUNE_EVERY = 6 * 3600
STAGE = ".agentops-undo-"
NOT_COVERED = ("Never taken back: commits, branches, pushes, messages, databases, running programs, "
               "files outside this folder and files Git ignores.")

SECRET_NAME = re.compile(
    r"""^\.env(\..+|rc)?$|\.env$|\.(pem|key|p12|pfx|jks|keystore|kdbx|ppk|gpg|age|tfvars|tfstate)$|\.tfstate\.
    |^id_(rsa|dsa|ecdsa|ed25519)(?!.*\.pub$)|^\.(netrc|npmrc|pypirc|pgpass|git-credentials|htpasswd)$
    |^\.?(credentials?|secrets?|auth)(\.(json|ya?ml|toml|txt|ini|env|cfg))?$|^(service[-_]account|client_secret).*\.json$|^kubeconfig""",
    re.I | re.X)
SECRET_SAMPLE = re.compile(r"\.(example|sample|template|dist)$", re.I)
SECRET_DIR = {".ssh", ".gnupg", ".aws", ".kube"}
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


class TooSlow(BaseException):
    pass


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
    base = os.environ.get("AGENTOPS_UNDO_HOME")
    if base:
        return Path(base)
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "agentops/undo"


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

    @contextlib.contextmanager
    def locked(self, wait: float = 2):
        self.dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(self.dir / "lock", "a") as handle:
            until = time.monotonic() + wait
            while True:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() > until:
                        raise Refused("another save point or undo is running in this folder",
                                      fix="try again in a moment", code=75) from None
                    time.sleep(0.02)
            if not (self.dir / "folder.json").exists():
                write_atomic(self.dir / "folder.json", json.dumps({"path": self.top}).encode())
            yield self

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

    def save(self, state: dict, **record) -> dict:
        raw = json.dumps(state, sort_keys=True).encode()
        name = hashlib.sha256(raw).hexdigest()
        if not (self.dir / "states" / name).exists():
            write_atomic(self.dir / "states" / name, zlib.compress(raw, 1))
        record = {"id": self._next(), "time": time.time(), "state": name, **record}
        write_atomic(self.dir / "saves" / f"{record['id']:08d}.json", json.dumps(record).encode())
        return record

    def mark(self, kind: str, session: str) -> None:
        """Note work that has no save point, so that another turn does not claim it."""
        write_atomic(self.dir / "saves" / f"{self._next():08d}.json", json.dumps(
            {"id": self._next(), "time": time.time(), "state": None, "kind": kind, "session": session}).encode())

    def _next(self) -> int:
        return max((int(p.stem) for p in (self.dir / "saves").glob("*.json")), default=0) + 1

    def drop(self, record: dict) -> None:
        (self.dir / "saves" / f"{record['id']:08d}.json").unlink(missing_ok=True)

    def state(self, record: dict) -> dict:
        try:
            raw = zlib.decompress((self.dir / "states" / record["state"]).read_bytes())
        except (OSError, zlib.error):
            raw = b""
        if hashlib.sha256(raw).hexdigest() != record["state"]:
            raise Refused("the save point is damaged or gone", code=1)
        return json.loads(raw)

    def prune(self, now: float) -> None:
        """Remove old turns and undos, then everything no save point refers to."""
        groups: dict[int, list[dict]] = {}
        for record in self.saves():
            groups.setdefault(record.get("of") or record["id"], []).append(record)
        kept: list[list[dict]] = []
        for undo, days, most in ((False, TURN_DAYS, TURN_MAX), (True, UNDO_DAYS, UNDO_MAX)):
            mine = [g for _, g in sorted(groups.items()) if (g[0]["kind"] == "undo") is undo]
            fresh = [g for g in mine if g[-1]["time"] > now - days * 86400][-most:]
            for group in mine:
                if group in fresh:
                    kept.append(group)
                else:
                    for record in group:
                        self.drop(record)
        size = self._sweep(kept)
        for group in [g for g in kept if g[0]["kind"] == "turn"]:
            if size <= STORE_MAX:
                break
            for record in group:
                self.drop(record)
            kept.remove(group)
            size = self._sweep(kept)

    def _sweep(self, groups: list[list[dict]]) -> int:
        names, oids = set(), set()
        for record in (r for g in groups for r in g):
            if record.get("state") is None or record["state"] in names:
                continue
            names.add(record["state"])
            with contextlib.suppress(Refused):
                for wt, idx in self.state(record)["entries"].values():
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


def prune_all(store: Store) -> None:
    """At most every few hours: this folder, then stores nobody has used for a long time."""
    now, stamp = time.time(), store.dir / "pruned"
    if stamp.exists() and stamp.stat().st_mtime > now - PRUNE_EVERY:
        return
    stamp.touch()
    store.prune(now)
    for other in store_root().iterdir():
        with contextlib.suppress(OSError):
            if other.name == "notices":
                for notice in other.iterdir():
                    if notice.stat().st_mtime < now - TURN_DAYS * 86400:
                        notice.unlink()
            elif (other / "folder.json").exists() and other != store.dir:
                newest = max((p.stat().st_mtime for p in other.glob("saves/*.json")),
                             default=(other / "folder.json").stat().st_mtime)
                if newest < now - UNDO_DAYS * 86400:
                    shutil.rmtree(other)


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
        too_many = crowded(new)
        left.update({f + "/": f"over {MAX_FOLDER_FILES} new files" for f in too_many
                     if not any(p in too_many for p in parents(f))})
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
                entries[path] = [["x", "a submodule", None], idx]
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
            elif not any(p in too_many for p in parents(path)):
                entries[path] = [self.capture(path), entries.get(path, [None, None])[1]]
        if attributes or config or os.path.exists(os.path.join(repo.gitdir, "info/attributes")) \
                or os.path.exists(os.path.expanduser("~/.config/git/attributes")):
            for path, idx in self.converted(b"filter." in config):
                if path not in entries:
                    entries[path] = [self.capture(path), idx]
        self.keep_staged(staged)
        state = {"head": head, "branch": branch, "entries": entries, "left": left, "ignored": sorted(ignored),
                 "was_ignored": sorted(exposed),
                 "dirs": sorted(d for d in os.fsdecode(folders).split("\0") if d.endswith("/"))}
        if self.write:
            write_atomic(self.cache_path, json.dumps(self.cache).encode())
        return state

    def converted(self, filters: bool):
        """Unchanged files whose bytes differ from Git's copy (line endings, filters)."""
        filtered = set()
        if filters:
            out = self.repo.run("ls-files", "-z", "--", ":(exclude,attr:!filter)", check=False).stdout
            filtered = set(os.fsdecode(out).split("\0"))
        out = self.repo.run("ls-files", "-z", "--format=%(objectmode) %(objectname) %(objectsize) %(path)").stdout
        for row in out.split(b"\0")[:-1]:
            mode, oid, size, name = os.fsdecode(row).split(" ", 3)
            if not mode.startswith("100"):
                continue
            with contextlib.suppress(OSError):
                if name in filtered or str(os.lstat(self.repo.abs(name)).st_size) != size:
                    yield name, [mode, oid]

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
        if self.kind == "turn" and len(ends) > 1:
            self.notes.append("The agent went on after its first stop; changes made in between are included.")
        if not ends:
            later = [s for s in saves if s["id"] > self.id and s["kind"] == "turn" and s["session"] == first["session"]]
            self.last = later[0] if later else None
            until = "the next message" if later else "now"
            self.notes.append(f"The end was not recorded, so everything changed until {until} is included, "
                              "also by you or a program.")
        stop = self.last["id"] if self.last else float("inf")
        self.others = {s["session"] for s in saves
                       if self.id < s["id"] < stop and s.get("of") != self.id and s["session"] != first["session"]}
        if any(self.id < s["id"] < stop and s["kind"] == "undo" for s in saves):
            self.others.add("an undo")
        if any(self.id < s["id"] < stop and s["kind"] == "blind" and s["session"] == first["session"] for s in saves):
            self.others.add("a turn that could not be saved")
        if self.kind == "turn":  # turns of other sessions that were still open when this one began
            open_turns: dict[str, dict] = {}
            for s in saves:
                if s["id"] < self.id and s["session"] != first["session"] and s["kind"] in ("turn", "end", "blind", "blind-end"):
                    open_turns[s["session"]] = s
            self.others |= {k for k, s in open_turns.items()
                            if s["kind"] in ("turn", "blind")}
        self.undone_by = next((s["id"] for s in reversed(saves) if s["kind"] == "undo" and s.get("target") == self.id
                               and s.get("complete")), None)


def find_turn(saves: list[dict], wanted: int | None, session: str | None) -> Turn:
    starts = [s for s in saves if s["kind"] in ("turn", "undo") and (not session or s["session"].startswith(session))]
    if wanted is None:
        for s in reversed(starts):
            turn = Turn(saves, s)
            if s["kind"] == "turn" and not still_undone(saves, turn):
                return turn
        raise Refused("no turn is recorded in this folder", "save points come from the hooks, and only from now on",
                      "see docs/runbooks/undo.md for the setting", code=3)
    for s in starts:
        if s["id"] == wanted:
            return Turn(saves, s)
    raise Refused(f"no turn {wanted} in this folder", fix="agentops undo list", code=3)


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
        self.already = 0
        self.notes = list(turn.notes)
        self._branch()

        def within(path: str, chosen: list[str]) -> bool:
            return any(c in (".", path) or path.startswith(c + "/") for c in chosen)

        paths = differing(self.before, after)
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
            if name.startswith(STAGE):
                self.notes.append(f"An earlier undo was cut off. Files it had moved aside are in {name}.")
        removing = {p for p, (_, present) in self.wt.items() if present}
        for path, (target, present) in self.wt.items():
            reason = self._in_the_way(path, target, present, removing)
            if reason:
                self.blocked[path] = reason
        if turn.others and (not only or "." in only):
            who = ", ".join(sorted(s if " " in s else short(s) for s in turn.others))
            self.blocked["(another session)"] = (
                f"{who} also worked here during this turn, so its changes can't be told apart. "
                "Name the files that belong to this turn with --only PATH")
        self._content()
        linked = [p for p, (_, present) in self.wt.items() if present and present[0] == "f"
                  and os.lstat(repo.abs(p)).st_nlink > 1]
        if linked:
            self.notes.append("Has a second name (hard link) that keeps the present content: "
                              + ", ".join(show(p) for p in linked[:5]))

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
        facts = [self.turn.id, self.now.state["head"], self.now.state["branch"], self.wt, self.idx, self.stays, self.blocked]
        return hashlib.sha256(json.dumps(facts, sort_keys=True).encode()).hexdigest()[:8]

    def groups(self) -> list[tuple[str, dict[str, str]]]:
        put = {p: "" for p, (t, n) in self.wt.items() if t and n}
        back = {p: "" for p, (t, n) in self.wt.items() if t and not n}
        gone = {p: "" for p, (t, n) in self.wt.items() if not t}
        staged = {p: "" for p in self.idx if p not in self.wt}
        return [("Change back", put), ("Bring back", back), ("Remove", gone), ("Staged state only", staged),
                ("Can't be taken back", self.stays), ("Stops the undo", self.blocked)]

    def render(self, everything: bool = False) -> str:
        first = self.turn.first
        what = f"Turn {self.turn.id}" if self.turn.kind == "turn" else f"Undo {self.turn.id} (of {first.get('target')})"
        lines = [f"{what}, session {short(first['session'])}, {ago(first['time'])}, in {show(self.repo.top)}", ""]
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
            lines.append("Nothing to change: the files are already as they were before.")
        if self.already:
            lines.append(f"Already as before: {self.already}")
        return "\n".join(lines + [""] + self.notes + [NOT_COVERED])

    def data(self) -> dict:
        names = ("change_back", "bring_back", "remove", "staged_only", "cannot_take_back", "stops")
        return {"schema": "agentops.undo-plan/v1", "turn": self.turn.id, "folder": self.repo.top, "confirm": self.code(),
                "notes": [*self.notes, NOT_COVERED],
                **{n: [{"path": p, **({"reason": r} if r else {})} for p, r in sorted(paths.items())]
                   for n, (_, paths) in zip(names, self.groups())}}


# --- Putting files back -------------------------------------------------------------

class IndexLock:
    """Git's own lock, so that no Git command changes the staged state meanwhile."""

    def __init__(self, repo: Repo):
        self.repo, self.index = repo, os.path.join(repo.gitdir, "index")
        self.path, self.work, self.held = self.index + ".lock", self.index + ".agentops-undo", False

    def __enter__(self):
        for attempt in (1, 2):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
                break
            except FileExistsError:
                if attempt == 2 or not self._left_by_dead_undo():
                    raise Refused("another Git command is running here", "Git's index.lock exists",
                                  "wait for it; if none is running, a crashed one left " + self.path, code=75) from None
                os.unlink(self.path)
        with os.fdopen(fd, "w") as handle:
            handle.write(f"agentops undo {os.getpid()}\n")
        self.held = True
        return self

    def _left_by_dead_undo(self) -> bool:
        try:
            with open(self.path, "rb") as handle:
                match = re.fullmatch(rb"agentops undo (\d+)\n", handle.read(64))
            if not match:
                return False
            os.kill(int(match[1]), 0)
        except ProcessLookupError:
            return True
        except OSError:
            return False
        return False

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
        os.replace(self.work, self.path)
        os.replace(self.path, self.index)
        self.held = False

    def __exit__(self, *_):
        for path in (self.work, self.work + ".lock") + ((self.path,) if self.held else ()):
            with contextlib.suppress(OSError):
                os.unlink(path)


class Exchange:
    """Swaps files so that any failure puts everything back.

    New versions are written first, next to nothing. Then each present file is moved
    aside, compared with what the fresh save point holds, and replaced without
    overwriting. Nothing is deleted before all of that has worked.
    """

    def __init__(self, plan: Plan):
        self.plan, self.repo, self.store = plan, plan.repo, plan.store
        self.stage = tempfile.mkdtemp(prefix=STAGE, dir=self.repo.top)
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
            for folder in reversed(parents(path)):
                folder = self.repo.abs(folder)
                if not os.path.lexists(folder):
                    self.done.append(("folder", folder, None))
                    os.mkdir(folder)
                elif os.path.islink(folder) or not os.path.isdir(folder):
                    raise Refused(f"{show(path)}: something appeared in the way")
            if os.path.isdir(full) and not os.path.islink(full):
                for base, _, _ in os.walk(full, topdown=False):
                    self.done.append(("emptied", base, None))
                    os.rmdir(base)
            self.done.append(("placed", full, os.lstat(new).st_ino))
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
                if what == "placed" and os.lstat(full).st_ino == extra:
                    os.unlink(full)
                elif what == "folder":
                    os.rmdir(full)
                elif what == "emptied":
                    os.mkdir(full)
                elif what == "moved" and os.path.lexists(extra):
                    if os.path.lexists(full):
                        clean = False
                    else:
                        os.rename(extra, full)
            except OSError:
                clean = clean and what != "moved"
        if clean:
            shutil.rmtree(self.stage, ignore_errors=True)
        return clean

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
    before = {n: signal.signal(n, handler) for n in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    try:
        yield
    finally:
        for number, old in before.items():
            signal.signal(number, old)


def apply(repo: Repo, store: Store, turn: Turn, only: list[str], leave: list[str], code: str) -> tuple[Plan, dict | None]:
    """Make a save point of the present, check the plan again, exchange the files."""
    with IndexLock(repo) as index:
        now = Scanner(repo, store, write=True).scan()
        plan = Plan(repo, store, turn, now, only, leave)
        if plan.code() != code:
            return plan, None
        record = store.save(now, kind="undo", session=turn.first["session"], target=turn.id)
        exchange = None
        try:
            index.prepare(plan.idx, store)
            exchange = Exchange(plan)
            exchange.ready()
            os.sync()
            exchange.swap()
            index.finish(plan.idx)
        except BaseException as exc:
            with signals(signal.SIG_IGN):
                if exchange and not exchange.back():
                    raise Refused("the undo stopped halfway and could not put everything back",
                                  f"{exc}. The files that were moved aside are in {exchange.stage}",
                                  f"agentops undo turn {record['id']}   # returns to the state before this undo",
                                  code=1) from exc
                store.drop(record)
            if isinstance(exc, Refused):
                raise
            raise Refused("the undo failed; every file is back where it was", str(exc) or type(exc).__name__, code=1) from exc
        exchange.tidy()
    record["complete"] = not only and not leave
    write_atomic(store.dir / "saves" / f"{record['id']:08d}.json", json.dumps(record).encode())
    with contextlib.suppress(Refused, OSError):
        store.save(Scanner(repo, store, write=True).scan(), kind="undone", of=record["id"], session=record["session"])
    return plan, record


def clear_stages(repo: Repo, store: Store) -> None:
    """Remove what a cut-off undo left behind, if all of it is saved."""
    for name in os.listdir(repo.top):
        stage = repo.abs(name)
        if not name.startswith(STAGE) or os.path.islink(stage):
            continue
        with contextlib.suppress(OSError):
            for old in Path(stage).glob("old-*"):
                oid = repo.oid(os.fsencode(os.readlink(old)) if old.is_symlink() else old.read_bytes())
                if not store.has(oid) and not repo.present([oid]):
                    break
            else:
                shutil.rmtree(stage)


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

def cmd_hook(_args) -> int:
    """Never stops a turn: any failure is one message per session, and exit 0."""
    try:
        event = json.load(sys.stdin)
        name, session = str(event.get("hook_event_name", "")), str(event["session_id"])
    except (ValueError, KeyError, AttributeError):
        return 0
    begins = name == "UserPromptSubmit"
    if event.get("agent_id") or not (begins or name in ("Stop", "StopFailure", "Interrupt", "SessionEnd")):
        return 0
    key = str(event.get("prompt_id") or event.get("turn_id") or "")
    notice = store_root() / "notices" / hashlib.sha256(session.encode()).hexdigest()[:16]
    try:
        told = json.loads(notice.read_bytes())
    except (OSError, ValueError):
        told = {"told": [], "paused": []}
    problem = ""

    def too_slow(*_):
        raise TooSlow

    signal.signal(signal.SIGALRM, too_slow)
    folder = ""
    store = None
    try:
        signal.setitimer(signal.ITIMER_REAL, HOOK_SECONDS)
        # A turn may end in another folder than it began; its end belongs to the first.
        repo = Repo(str((not begins and told.get("folder")) or event.get("cwd") or os.getcwd()))
        folder = repo.top
        store = Store(folder)
        if folder in told["paused"]:
            raise Refused(f"saving took over {HOOK_SECONDS} seconds, so it is off for this folder in this session")
        with store.locked():
            if shutil.disk_usage(store.dir).free < MIN_FREE:
                raise Refused("the disk is almost full")
            if begins:
                store.save(Scanner(repo, store, write=True).scan(), kind="turn", session=session, key=key)
                if told.get("folder") != folder:
                    told["folder"] = folder
                    write_atomic(notice, json.dumps(told).encode())
            else:
                saves = store.saves()
                mine = [s for s in saves if s["kind"] in ("turn", "blind") and s["session"] == session]
                ended = bool(mine) and any(s.get("of") == mine[-1]["id"] for s in saves)
                if mine and mine[-1]["kind"] == "blind":
                    store.mark("blind-end", session)
                # A second stop counts when a hook had sent the agent back to work. A late one
                # would add what the person did since the first.
                elif mine and mine[-1]["key"] == key and (not ended or event.get("stop_hook_active")):
                    store.save(Scanner(repo, store, write=True).scan(), kind="end", of=mine[-1]["id"], session=session)
                signal.setitimer(signal.ITIMER_REAL, HOOK_SECONDS)
                with contextlib.suppress(TooSlow):
                    prune_all(store)
    except Refused as exc:
        problem = str(exc)
    except TooSlow:
        problem = f"saving took over {HOOK_SECONDS} seconds, so it is off for this folder in this session"
        told["paused"].append(folder)
    except Exception as exc:  # the turn matters more than its save point
        problem = getattr(exc, "strerror", None) or type(exc).__name__
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
    if problem and store:
        with contextlib.suppress(Refused, OSError), store.locked():
            store.mark("blind" if begins else "blind-end", session)
    if problem and problem not in told["told"]:
        told["told"].append(problem)
        with contextlib.suppress(OSError):
            write_atomic(notice, json.dumps(told).encode())
        print(json.dumps({"systemMessage": f"agentops undo: this turn can't be taken back: {problem}."}))
    return 0


def cmd_list(args) -> int:
    repo = Repo(os.getcwd())
    store = Store(repo.top)
    saves = store.saves()
    starts = [s for s in saves if s["kind"] in ("turn", "undo") and (not args.session or s["session"].startswith(args.session))]
    shown = starts[::-1] if args.all else starts[::-1][:args.limit]
    now = None
    rows = []
    for first in shown:
        turn = Turn(saves, first)
        try:
            if turn.last is None and now is None:
                now = View(repo, Scanner(repo, store, write=False).scan())
            last = View(repo, store.state(turn.last)) if turn.last else now
            files: int | None = len(differing(View(repo, store.state(first)), last))
        except Refused:
            files = None
        rows.append({"id": turn.id, "kind": turn.kind, "target": first.get("target"), "time": iso(first["time"]),
                     "session": first["session"], "files": files, "end_recorded": bool(turn.last),
                     "taken_back_by": turn.undone_by if still_undone(saves, turn) else None,
                     "_ago": ago(first["time"])})
    if args.json:
        rows = [{k: v for k, v in r.items() if k[0] != "_"} for r in rows]
        print(json.dumps({"schema": "agentops.undo-list/v1", "folder": repo.top, "turns": rows,
                          "hidden": len(starts) - len(shown)}))
        return 0
    if not rows:
        print("No turn is recorded in this folder. Save points come from the hooks: docs/runbooks/undo.md")
        return 0
    print(f"{'ID':>5}  {'WHEN':<12} {'SESSION':<9} {'FILES':>5}  WHAT")
    for r in rows:
        what = "turn" if r["kind"] == "turn" else f"undo of {r['target']}"
        what += f", taken back by {r['taken_back_by']}" if r["taken_back_by"] else ""
        files = "?" if r["files"] is None else r["files"]
        print(f"{r['id']:>5}  {r['_ago']:<12} {short(r['session']):<9} {files:>5}  {what}")
    if len(starts) > len(shown):
        print(f"… {len(starts) - len(shown)} older ones hidden (--all)")
    print("next: agentops undo turn ID")
    return 0


def cmd_turn(args) -> int:
    repo = Repo(os.getcwd())
    store = Store(repo.top)
    if not store.dir.exists():
        find_turn([], args.id, None)

    def inside(path: str) -> str:
        full = os.path.normpath(os.path.join(os.path.realpath(os.getcwd()), path))
        return os.path.relpath(full, os.path.realpath(repo.top))

    only, leave = [inside(p) for p in args.only], [inside(p) for p in args.leave]
    with store.locked():
        saves = store.saves()
        broken = cut_off(saves)
        if broken and args.id != broken:
            raise Refused("an earlier undo was cut off halfway", "some files may be missing until it is taken back",
                          f"agentops undo turn {broken}")
        turn = find_turn(saves, args.id, args.session)
        plan = Plan(repo, store, turn, Scanner(repo, store, write=False).scan(), only, leave)
    if not args.confirm or plan.blocked or plan.empty:
        print(json.dumps(plan.data()) if args.json else plan.render(args.all))
    if plan.blocked:
        args.json = False  # the plan already says it
        raise Refused("nothing was changed: " + ("something stops this undo" if len(plan.blocked) == 1
                                                 else f"{len(plan.blocked)} things stop this undo"),
                      fix="take back later turns first, or leave files out with --except PATH")
    if plan.empty or args.dry_run:
        return 0
    code = args.confirm
    if not code:
        if args.json or not (sys.stdin.isatty() and sys.stdout.isatty()):
            if not args.json:
                chosen = "".join(f" {flag} {shlex.quote(p)}" for flag, given in (("--only", args.only), ("--except", args.leave))
                                 for p in given)
                print(f"\nnext: agentops undo turn {turn.id}{chosen} --confirm {plan.code()}")
            return 0
        if input("\nPut the files back? This can be undone. [y/N] ").strip().lower() not in ("y", "yes"):
            print("Nothing was changed.")
            return 0
        code = plan.code()

    def stop(*_):
        raise KeyboardInterrupt

    with signals(stop), store.locked():
        plan, record = apply(repo, store, turn, only, leave, code)
        if record and broken:
            clear_stages(repo, store)
    if record is None:
        print(json.dumps(plan.data()) if args.json else plan.render(args.all))
        args.json = False
        raise Refused("nothing was changed: the folder is not as it was at the preview",
                      fix=f"read the new preview above, then use --confirm {plan.code()}")
    if args.json:
        print(json.dumps({"schema": "agentops.undo-receipt/v1", "turn": turn.id, "undo": record["id"],
                          "files": len(plan.wt), "staged": len(plan.idx), "cannot_take_back": sorted(plan.stays)}))
    else:
        print(f"● took back {'turn' if turn.kind == 'turn' else 'undo'} {turn.id}: {len(plan.wt)} file(s) put back"
              + (f", {len(plan.stays)} could not be" if plan.stays else ""))
        print(f"next: agentops undo turn {record['id']}   # brings the changes back")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agentops undo", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", metavar="{list,turn,hook}")
    p = sub.add_parser("list", aliases=["ls"], help="turns in this folder that can be taken back")
    p.add_argument("--session", help="only this session (the first characters are enough)")
    p.add_argument("--limit", type=int, default=10)
    p.add_argument("--all", action="store_true")
    p.add_argument("--json", action="store_true")
    p.set_defaults(run=cmd_list)
    p = sub.add_parser("turn", help="put files back as they were before a turn (changes files, after a preview)")
    p.add_argument("id", nargs="?", type=int, help="number from `agentops undo list`; default: the latest turn")
    p.add_argument("--session", help="the latest turn of this session (the first characters are enough)")
    p.add_argument("--only", action="append", default=[], metavar="PATH", help="only this file or folder (repeatable)")
    p.add_argument("--except", dest="leave", action="append", default=[], metavar="PATH", help="leave this one as it is (repeatable)")
    p.add_argument("--dry-run", action="store_true", help="only show the preview")
    p.add_argument("--confirm", metavar="CODE", help="the code of the preview; stops if anything changed since")
    p.add_argument("--all", action="store_true", help="name every file in the preview")
    p.add_argument("--json", action="store_true")
    p.set_defaults(run=cmd_turn)
    p = sub.add_parser("hook", help="save point from a hook event on stdin (writes to the store, never to the folder)")
    p.set_defaults(run=cmd_hook)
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
