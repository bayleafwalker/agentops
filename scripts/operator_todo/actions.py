"""Reviewed actions: read from the main branch of an allowed repository, never from a request.

A request names an action id and typed parameters. The definition and every script it
uses are fetched from the repository's own server at one commit and kept in memory. Every
check and run gets a new private copy, so a changed checkout, branch or old copy has no effect.
"""
from __future__ import annotations

import io
import json
import os
import re
import shlex
import signal
import stat
import subprocess
import tarfile
import tempfile
import threading
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import text
from .entry import ACTION_ID, NAME

ACTION_FILE = ".agentops/todo-actions.toml"
SCHEMA = "agentops-todo-actions/v1"
CONFIG_SCHEMA = "agentops-todo-config/v1"
ROOT = Path(__file__).resolve().parents[2]
_PLACE = re.compile(r"\{([a-z][a-z0-9_]{0,31})\}")
INTERPRETERS = ("python3", "bash", "sh", "node")
NOT_DONE = 10  # a crash usually ends with 1 or 2, so those say nothing about the step
_CHECK_ENV = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR", "XDG_RUNTIME_DIR",
              "SSH_AUTH_SOCK", "SSL_CERT_FILE", "NIX_SSL_CERT_FILE")
_RUN_ENV = (*_CHECK_ENV, "TERM", "COLORTERM", "TERMINFO", "TERMINFO_DIRS", "GPG_TTY", "DISPLAY", "WAYLAND_DISPLAY",
            "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS")


class ActionError(RuntimeError):
    """A plain sentence for the user or the author."""


@dataclass(frozen=True)
class Action:
    id: str
    effect: str
    way_back: str
    check: tuple[str, ...]
    run: tuple[str, ...] = ()
    ready: tuple[str, ...] = ()
    needs_terminal: bool = False
    needs_key: bool = False
    auto_check: bool = False
    check_seconds: int = 20
    settle_seconds: int = 0
    params: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass(frozen=True)
class Ready:
    """An action bound to one commit and one set of parameters: what is shown is what runs."""
    action: Action
    repo: str
    commit: str
    params: dict[str, str]
    url: str
    files: bytes = field(repr=False)  # the commit as a tar
    base: Path = field(repr=False)

    def argv(self, part: str, root: Path) -> list[str]:
        out = []
        for word in getattr(self.action, part):
            # Only the reviewed definition can name a file; a parameter value cannot.
            out.append(str(root / word[2:]) if word.startswith("@/")
                       else _PLACE.sub(lambda m: self.params[m[1]], word))
        return out

    def shown(self, part: str) -> str:
        """The command as it will run, with the unpacked commit written as @/."""
        words = [_PLACE.sub(lambda m: self.params[m[1]], word) for word in getattr(self.action, part)]
        return shlex.join(words)

    def what(self) -> str:
        """The reviewed effect with its parameters; this, not the title, says what happens."""
        given = ", ".join(f"{k}={v}" for k, v in sorted(self.params.items()))
        return self.action.effect + (f" ({given})" if given else "")

    def source(self) -> str:
        return f"{self.repo}, main at {self.commit[:10]}"


def parse(raw: str) -> dict[str, Action]:
    """Read an action file strictly; one mistake refuses the whole file."""
    try:
        doc = tomllib.loads(raw)
    except tomllib.TOMLDecodeError as exc:
        raise ActionError(f"the action file is not valid TOML: {exc}") from None
    if doc.get("schema") != SCHEMA or set(doc) - {"schema", "actions"} or not isinstance(doc.get("actions", {}), dict):
        raise ActionError(f'the action file needs schema = "{SCHEMA}" and [actions.<id>] tables')
    return {name: _action(name, body) for name, body in doc.get("actions", {}).items()}


def _action(name: str, body: Any) -> Action:
    def bad(why: str) -> ActionError:
        return ActionError(f"action {text.clean(name)}: {why}")

    if not ACTION_ID.fullmatch(name) or not isinstance(body, dict):
        raise bad("the id must be a-z, 0-9 and -")
    known = set(Action.__dataclass_fields__) - {"id"}
    if set(body) - known:
        raise bad("unknown fields: " + ", ".join(sorted(set(body) - known)))
    for name_ in ("effect", "way_back"):
        value = body.get(name_)
        if not isinstance(value, str) or not value.strip() or "\n" in value or len(value) > 300:
            raise bad(f"{name_} must be one sentence of at most 300 characters")
        if text.clean(value) != value:
            raise bad(f"{name_} holds control or invisible characters")
    for flag in ("needs_terminal", "needs_key", "auto_check"):
        if type(body.get(flag, False)) is not bool:
            raise bad(f"{flag} must be true or false")
    for name_, low, high in (("check_seconds", 1, 300), ("settle_seconds", 0, 900)):
        value = body.get(name_, low)
        if type(value) is not int or not low <= value <= high:
            raise bad(f"{name_} must be from {low} to {high}")

    params = body.get("params", {})
    if not isinstance(params, dict):
        raise bad("params must be a table")
    for key, rule in params.items():
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,31}", key) or not isinstance(rule, dict):
            raise bad(f"parameter name {text.clean(key)} must be a-z, 0-9 and _")
        shape = {"choice": {"values"}, "integer": {"min", "max"}, "text": {"pattern", "max_length"}}.get(str(rule.get("type")))
        if shape is None or set(rule) != shape | {"type"}:
            raise bad(f"parameter {key} must be a choice (values), integer (min, max) or text (pattern, max_length)")
        if rule["type"] == "choice" and not (isinstance(rule["values"], list) and rule["values"] and all(
                isinstance(v, str) and v and not v.startswith("-") and text.clean(v) == v for v in rule["values"])):
            raise bad(f"parameter {key}: values must be plain texts that do not start with -")
        if rule["type"] == "integer" and not (type(rule["min"]) is int and type(rule["max"]) is int
                                               and 0 <= rule["min"] <= rule["max"]):
            raise bad(f"parameter {key}: min and max must be whole numbers from 0")
        if rule["type"] == "text":
            try:
                re.compile(rule["pattern"])
                if type(rule["max_length"]) is not int or not 1 <= rule["max_length"] <= 200:
                    raise ValueError
            except (re.error, TypeError, ValueError):
                raise bad(f"parameter {key}: needs a valid pattern and max_length from 1 to 200") from None

    commands: dict[str, tuple[str, ...]] = {}
    for part in ("check", "run", "ready"):
        words = body.get(part, [])
        if part == "check" and not words:
            raise bad(f"check is missing: a read-only script that ends with 0 when done and {NOT_DONE} when not done")
        if not isinstance(words, list) or any(not isinstance(w, str) or not w or text.clean(w) != w for w in words):
            raise bad(f"{part} must be a list of plain texts")
        if words:
            # Only a script of the same commit: no inline code, no wrapper, no option before it.
            script = words[1] if words[0] in INTERPRETERS and len(words) > 1 else words[0]
            if not script.startswith("@/"):
                raise bad(f"{part} must be a script of this repository: @/path, or one of "
                          f"{', '.join(INTERPRETERS)} followed by @/path")
            for word in words:
                if word.startswith("@/") and (_PLACE.search(word) or ".." in word.split("/")):
                    raise bad(f"{part}: a @/path cannot hold a parameter or ..")
            unknown = {m for w in words for m in _PLACE.findall(w)} - set(params)
            if unknown:
                raise bad(f"{part} uses unknown parameters: " + ", ".join(sorted(unknown)))
        commands[part] = tuple(words)
    return Action(id=name, **{k: v for k, v in body.items() if k not in ("check", "run", "ready", "params")},
                  params=params, **commands)


def bind(action: Action, given: dict[str, Any]) -> dict[str, str]:
    """Check the parameters of a request against the reviewed types."""
    if set(given) != set(action.params):
        raise ActionError(f"action {action.id} needs exactly these parameters: "
                          + (", ".join(sorted(action.params)) or "none"))
    out = {}
    for key, rule in action.params.items():
        value = given[key]
        if rule["type"] == "integer":
            fine = type(value) is int and rule["min"] <= value <= rule["max"]
        elif rule["type"] == "choice":
            fine = isinstance(value, str) and value in rule["values"]
        else:
            fine = (isinstance(value, str) and 0 < len(value) <= rule["max_length"] and not value.startswith("-")
                    and text.clean(value) == value and re.fullmatch(rule["pattern"], value) is not None)
        if not fine:
            allowed = (f"a whole number from {rule['min']} to {rule['max']}" if rule["type"] == "integer"
                       else "one of " + ", ".join(rule["values"]) if rule["type"] == "choice"
                       else f"text that matches {rule['pattern']}, at most {rule['max_length']} characters")
            raise ActionError(f"parameter {key} does not fit what the reviewed action allows: {text.clean(allowed)}")
        out[key] = str(value)
    return out


@dataclass
class Config:
    """Which repositories may define actions. Kept by the user, outside every repository."""
    remotes: list[str]
    workspace: Path
    store_repo: str = "agentops"
    default_item: int | None = None
    profile: str = ""
    ledger: Path | None = None  # the folder of the audit ledger that keeps what came of the entries

    @staticmethod
    def path() -> Path:
        base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
        return Path(os.environ.get("AGENTOPS_TODO_CONFIG") or Path(base) / "agentops" / "todo.json")

    @classmethod
    def load(cls) -> "Config":
        path = cls.path()
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            # Without settings, trust the account this program itself came from.
            return cls(remotes=_own_account(), workspace=_main_checkout().parent)
        except (OSError, ValueError):
            raise ActionError(f"the settings file {path} cannot be read as JSON") from None
        fields = {"schema", "remotes", "workspace", "store_repo", "default_item", "profile", "ledger"}
        if (not isinstance(doc, dict) or doc.get("schema") != CONFIG_SCHEMA or set(doc) - fields
                or not isinstance(doc.get("remotes", []), list)
                or any(not isinstance(r, str) or not re.fullmatch(r"\S+[/:]", r) for r in doc.get("remotes", []))
                or type(doc.get("default_item", 1)) is not int
                or any(not isinstance(doc.get(k, ""), str) for k in ("workspace", "store_repo", "profile", "ledger"))):
            raise ActionError(f"the settings file {path} is not a valid {CONFIG_SCHEMA}; "
                              "each of remotes must end with / or :")
        return cls(remotes=doc.get("remotes", []), workspace=Path(doc.get("workspace") or ROOT.parent).expanduser(),
                   store_repo=doc.get("store_repo") or "agentops", default_item=doc.get("default_item"),
                   profile=str(Path(doc["profile"]).expanduser()) if doc.get("profile") else "",
                   ledger=Path(doc["ledger"]).expanduser() if doc.get("ledger") else None)


def _git(*args: str, cwd: Path | None = None, timeout: int = 60) -> bytes:
    env = {k: v for k, v in os.environ.items() if k in _CHECK_ENV}
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        done = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=cwd, env=env, timeout=timeout,
                              stdin=subprocess.DEVNULL, capture_output=True, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise ActionError("git did not answer in time") from None
    if done.returncode:
        raise ActionError("git refused: " + text.clip(text.clean(done.stderr.decode(errors="replace").strip()), 200))
    return done.stdout


def _main_checkout() -> Path:
    """The main checkout of this program, also when it runs from a linked worktree."""
    try:
        common = Path(_git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=ROOT).decode().strip())
    except ActionError:
        return ROOT
    return common.parent if common.name == ".git" else ROOT


def _own_account() -> list[str]:
    try:
        url = _git("config", "--local", "--get", "remote.origin.url", cwd=ROOT).decode().strip()
    except ActionError:
        return []
    return [url[:max(url.rfind("/"), url.rfind(":")) + 1]] if "/" in url or ":" in url else []


def _private_place() -> Path:
    """A directory that only this user can enter: the session's own, else the user's cache."""
    given = os.environ.get("XDG_RUNTIME_DIR")
    if given:
        try:
            found = os.stat(given)
            if stat.S_ISDIR(found.st_mode) and found.st_uid == os.getuid() and not found.st_mode & 0o077:
                return Path(given)
        except OSError:
            pass
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "agentops"


@contextmanager
def _private_directory(base: Path) -> Iterator[Path]:
    """A new directory with mode 700 that is gone afterwards."""
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="todo-", dir=base, ignore_cleanup_errors=True) as made:
        yield Path(made)


@contextmanager
def _unpacked(files: bytes, base: Path) -> Iterator[Path]:
    with _private_directory(base) as root:
        with tarfile.open(fileobj=io.BytesIO(files)) as archive:
            archive.extractall(root, filter=_safe_member)
        yield root


class Library:
    """Actions of the allowed repositories, each repository at one fetched commit."""

    def __init__(self, config: Config, base: Path | None = None) -> None:
        self.config = config
        self.base = base or _private_place()
        self._tips: dict[str, tuple[str, bytes]] = {}
        self._lock = threading.RLock()

    def url(self, repo: str) -> str:
        """The server address of an allowed repository; the request only gives its name."""
        if not NAME.fullmatch(repo):
            raise ActionError("that is not a repository name")
        checkout = self.config.workspace / repo
        if not (checkout / ".git").exists():
            raise ActionError(f"there is no checkout of {repo} here")
        url = _git("config", "--local", "--get", "remote.origin.url", cwd=checkout).decode().strip()
        for prefix in self.config.remotes:
            rest = url[len(prefix):] if url.startswith(prefix) else ""
            if rest and rest.removesuffix(".git") == repo:
                return url
            if rest:
                raise ActionError(f"the checkout called {repo} belongs to another repository: {text.clean(url)}")
        raise ActionError(f"{repo} is not on your list of allowed servers ({Config.path()})")

    def fetch(self, repo: str) -> str:
        """The commit that main has on the server right now."""
        with self._lock:
            url = self.url(repo)
            # A new repository each time: the settings of an old one could have been changed.
            with _private_directory(self.base) as bare:
                _git("init", "--quiet", "--bare", "--template=", cwd=bare)
                used = _git("ls-remote", "--get-url", url, cwd=bare).decode().strip()
                if used != url:
                    raise ActionError(f"your Git settings (insteadOf) send {text.clean(url)} to {text.clean(used)}, "
                                      "which is not the approved address")
                _git("fetch", "--quiet", "--depth", "1", "--no-tags", url, "+refs/heads/main:refs/heads/main",
                     cwd=bare, timeout=120)
                commit = _git("rev-parse", "--verify", "refs/heads/main^{commit}", cwd=bare).decode().strip()
                self._tips[repo] = commit, _git("archive", "--format=tar", commit, cwd=bare)
            return commit

    def prepare(self, wanted: dict[str, Any], *, fresh: bool = False) -> Ready:
        """Bind a request's action to the reviewed definition; `fresh` asks the server again."""
        try:
            return self._prepare(wanted, fresh)
        except ActionError:
            raise
        except Exception as exc:  # whatever is wrong on main, only this action is affected
            raise ActionError(f"its reviewed action cannot be read ({type(exc).__name__})") from None

    def forget(self) -> None:
        """Ask the servers again at the next use."""
        with self._lock:
            self._tips.clear()

    def _prepare(self, wanted: dict[str, Any], fresh: bool) -> Ready:
        repo, name = wanted["repo"], wanted["id"]
        with self._lock:
            if fresh or repo not in self._tips:
                self.fetch(repo)
            commit, files = self._tips[repo]
        with _unpacked(files, self.base) as root:
            path = root / ACTION_FILE
            if path.is_symlink() or not path.is_file():
                raise ActionError(f"{repo} has no reviewed actions on main")
            known = parse(path.read_text(encoding="utf-8"))
            action = known.get(name)
            if action is None:
                raise ActionError(f"{repo} has no reviewed action called {name} on main. "
                                  f"It has: {', '.join(sorted(known)) or 'none'}")
            for word in (*action.check, *action.run, *action.ready):
                path = root / word[2:]
                if word.startswith("@/") and not (path.is_file() and path.resolve().is_relative_to(root.resolve())):
                    raise ActionError(f"action {name} uses {word}, which is not on main")
        params = bind(action, wanted["params"])
        return Ready(action, repo, commit, params, self.url(repo), files, self.base)


def _safe_member(member: tarfile.TarInfo, root: str) -> tarfile.TarInfo | None:
    """Leave out what points outside the copy; the rest of the repository stays usable."""
    try:
        return tarfile.data_filter(member, root)
    except tarfile.FilterError:
        return None


def environment(names: tuple[str, ...]) -> dict[str, str]:
    """Only named variables, so that nothing else can change what a program loads."""
    return {name: os.environ[name] for name in names if name in os.environ}


@dataclass(frozen=True)
class Outcome:
    state: str  # "done", "not-done" or "unknown"
    detail: str


def check(ready: Ready, part: str = "check") -> Outcome:
    """Run a read-only command without a terminal. Only 0 is yes and only 10 is no."""
    try:
        with _unpacked(ready.files, ready.base) as root, subprocess.Popen(
                ready.argv(part, root), cwd=root, env=environment(_CHECK_ENV), stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True) as child:
            try:
                raw, _ = child.communicate(timeout=ready.action.check_seconds)
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL)
                child.communicate()
                return Outcome("unknown", f"no answer within {ready.action.check_seconds} seconds")
    except OSError as exc:
        return Outcome("unknown", f"could not start: {exc.strerror}")
    lines = [text.clean(line).strip() for line in raw.decode(errors="replace").splitlines()]
    detail = text.clip(next((line for line in reversed(lines) if line), ""), 300)
    if child.returncode in (0, NOT_DONE):
        return Outcome("done" if child.returncode == 0 else "not-done", detail)
    return Outcome("unknown", detail or f"it ended with code {child.returncode}")


def run(ready: Ready) -> int:
    """Run the action in the user's terminal. Ctrl-C reaches the action, not this program."""
    before = signal.signal(signal.SIGINT, lambda *_: None)
    try:
        with _unpacked(ready.files, ready.base) as root:
            return subprocess.run(ready.argv("run", root), cwd=root, env=environment(_RUN_ENV), check=False,
                                  stdin=None if ready.action.needs_terminal else subprocess.DEVNULL).returncode
    except OSError as exc:
        raise ActionError(f"it could not start: {exc.strerror}") from None
    finally:
        signal.signal(signal.SIGINT, before)
