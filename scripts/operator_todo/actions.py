"""Reviewed actions: read from the main branch of an allowed repository, never from a request.

A request names an action id and typed parameters. The definition and every script it
uses are fetched from the repository's own server at one commit into a private bare
cache and unpacked from there, so a changed working copy or branch has no effect.
"""
from __future__ import annotations

import io
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import tarfile
import tempfile
import threading
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import text
from .entry import ACTION_ID, NAME

ACTION_FILE = ".agentops/todo-actions.toml"
SCHEMA = "agentops-todo-actions/v1"
CONFIG_SCHEMA = "agentops-todo-config/v1"
ROOT = Path(__file__).resolve().parents[2]
_PROGRAM = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}")
_PLACE = re.compile(r"\{([a-z][a-z0-9_]{0,31})\}")
_SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "fish"}
_DROP_ENV = ("BASH_ENV", "ENV", "LD_PRELOAD", "PYTHONPATH", "PYTHONSTARTUP", "PYTHONHOME")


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
    directory: str = "reviewed"
    needs_terminal: bool = False
    needs_key: bool = False
    auto_check: bool = True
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
    root: Path
    directory: Path

    def argv(self, part: str) -> list[str]:
        out = []
        for word in getattr(self.action, part):
            # Only the reviewed definition can name a file; a parameter value cannot.
            out.append(str(self.root / word[2:]) if word.startswith("@/")
                       else _PLACE.sub(lambda m: self.params[m[1]], word))
        return out

    def shown(self, part: str) -> str:
        """The command as it will run, with the unpacked commit written as @/."""
        words = [_PLACE.sub(lambda m: self.params[m[1]], word) for word in getattr(self.action, part)]
        return shlex.join(words)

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
    if body.get("directory", "reviewed") not in ("reviewed", "checkout", "home"):
        raise bad("directory must be reviewed, checkout or home")

    params = body.get("params", {})
    if not isinstance(params, dict):
        raise bad("params must be a table")
    for key, rule in params.items():
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,31}", key) or not isinstance(rule, dict):
            raise bad(f"parameter name {text.clean(key)} must be a-z, 0-9 and _")
        shape = {"choice": {"values"}, "integer": {"min", "max"}, "text": {"pattern", "max_length"}}.get(rule.get("type"))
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
            raise bad("check is missing: a read-only command that ends with 0 when done and 1 when not done")
        if not isinstance(words, list) or any(not isinstance(w, str) or not w or text.clean(w) != w for w in words):
            raise bad(f"{part} must be a list of plain texts")
        if words:
            first = words[0]
            if not (first.startswith("@/") or _PROGRAM.fullmatch(first)):
                raise bad(f"{part} must start with a program name or @/path in this repository")
            for word in words:
                if word.startswith("@/") and (_PLACE.search(word) or ".." in word.split("/")):
                    raise bad(f"{part}: a @/path cannot hold a parameter or ..")
            if first.rsplit("/", 1)[-1] in _SHELLS and any(re.fullmatch(r"-[a-z]*c[a-z]*", w) for w in words[1:]):
                raise bad(f"{part}: no shell command lines; put it in a script")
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
            raise ActionError(f"parameter {key} does not fit what the reviewed action allows")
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
        fields = {"schema", "remotes", "workspace", "store_repo", "default_item", "profile"}
        if (not isinstance(doc, dict) or doc.get("schema") != CONFIG_SCHEMA or set(doc) - fields
                or not isinstance(doc.get("remotes", []), list)
                or any(not isinstance(r, str) or not re.fullmatch(r"\S+[/:]", r) for r in doc.get("remotes", []))
                or type(doc.get("default_item", 1)) is not int
                or any(not isinstance(doc.get(k, ""), str) for k in ("workspace", "store_repo", "profile"))):
            raise ActionError(f"the settings file {path} is not a valid {CONFIG_SCHEMA}; "
                              "each of remotes must end with / or :")
        return cls(remotes=doc.get("remotes", []), workspace=Path(doc.get("workspace") or ROOT.parent).expanduser(),
                   store_repo=doc.get("store_repo") or "agentops", default_item=doc.get("default_item"),
                   profile=str(Path(doc["profile"]).expanduser()) if doc.get("profile") else "")


def _git(*args: str, cwd: Path | None = None, timeout: int = 60) -> bytes:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") or k in ("GIT_SSH", "GIT_SSH_COMMAND")}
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


class Library:
    """Actions of the allowed repositories, each repository at one fetched commit."""

    def __init__(self, config: Config, scratch: Path | None = None) -> None:
        self.config = config
        cache = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
        self.cache = scratch or Path(cache) / "agentops" / "todo"
        self._temp: tempfile.TemporaryDirectory[str] | None = None
        self._roots: dict[tuple[str, str], Path] = {}
        self._tips: dict[str, str] = {}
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
            if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*?(?:\.git)?", rest):
                return url
        raise ActionError(f"{repo} is not on your list of allowed servers ({Config.path()})")

    def fetch(self, repo: str) -> str:
        """The commit that main has on the server right now."""
        with self._lock:
            url = self.url(repo)
            bare = self.cache / f"{repo}.git"
            if not bare.is_dir():
                self.cache.mkdir(mode=0o700, parents=True, exist_ok=True)
                _git("init", "--quiet", "--bare", str(bare))
            _git("fetch", "--quiet", "--depth", "1", "--no-tags", url, "+refs/heads/main:refs/heads/main", cwd=bare,
                 timeout=120)
            commit = _git("rev-parse", "--verify", "refs/heads/main^{commit}", cwd=bare).decode().strip()
            self._tips[repo] = commit
            return commit

    def tip(self, repo: str) -> str:
        with self._lock:
            return self._tips.get(repo) or self.fetch(repo)

    def _unpack(self, repo: str, commit: str) -> Path:
        with self._lock:
            if (repo, commit) not in self._roots:
                if self._temp is None:
                    self._temp = tempfile.TemporaryDirectory(prefix="agentops-todo-")
                root = Path(self._temp.name) / f"{repo}-{commit[:12]}"
                raw = _git("archive", "--format=tar", commit, cwd=self.cache / f"{repo}.git")
                with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
                    archive.extractall(root, filter="data")
                self._roots[repo, commit] = root
            return self._roots[repo, commit]

    def prepare(self, wanted: dict[str, Any], *, fresh: bool = False) -> Ready:
        """Bind a request's action to the reviewed definition; `fresh` asks the server again."""
        repo, name = wanted["repo"], wanted["id"]
        commit = self.fetch(repo) if fresh else self.tip(repo)
        root = self._unpack(repo, commit)
        path = root / ACTION_FILE
        if path.is_symlink() or not path.is_file():
            raise ActionError(f"{repo} has no reviewed actions on main")
        action = parse(path.read_text(encoding="utf-8")).get(name)
        if action is None:
            raise ActionError(f"{repo} has no reviewed action called {name} on main")
        for word in (*action.check, *action.run, *action.ready):
            if word.startswith("@/") and not (root / word[2:]).is_file():
                raise ActionError(f"action {name} uses {word}, which is not on main")
        params = bind(action, wanted["params"])
        directory = {"reviewed": root, "home": Path.home(), "checkout": self.config.workspace / repo}[action.directory]
        return Ready(action, repo, commit, params, root, directory)

    def close(self) -> None:
        if self._temp is not None:
            self._temp.cleanup()
            self._temp = None
            self._roots.clear()


def environment() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in _DROP_ENV}


@dataclass(frozen=True)
class Outcome:
    state: str  # "done", "not-done" or "unknown"
    detail: str


def check(ready: Ready, part: str = "check") -> Outcome:
    """Run a read-only command without a terminal. Only 0 is yes and only 1 is no."""
    argv = ready.argv(part)
    if shutil.which(argv[0]) is None:
        return Outcome("unknown", f"{text.clean(Path(argv[0]).name)} is not available here")
    try:
        with subprocess.Popen(argv, cwd=ready.directory, env=environment(), stdin=subprocess.DEVNULL,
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
    if child.returncode in (0, 1):
        return Outcome("done" if child.returncode == 0 else "not-done", detail)
    return Outcome("unknown", detail or f"it ended with code {child.returncode}")


def run(ready: Ready) -> int:
    """Run the action in the user's terminal. Ctrl-C reaches the action, not this program."""
    argv = ready.argv("run")
    before = signal.signal(signal.SIGINT, lambda *_: None)
    try:
        return subprocess.run(argv, cwd=ready.directory, env=environment(), check=False,
                              stdin=None if ready.action.needs_terminal else subprocess.DEVNULL).returncode
    except OSError as exc:
        raise ActionError(f"it could not start: {exc.strerror}") from None
    finally:
        signal.signal(signal.SIGINT, before)
