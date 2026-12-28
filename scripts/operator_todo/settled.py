"""Whether an entry is settled, asked of a few fixed sources without changing anything.

An agent writes the entry, so `done_when` is data and never a command: each condition is
one of the forms below. An answer is `settled`, `open`, `odd` (it ended another way) or
`unknown`. A source that fails, is slow or says something unexpected is `unknown`, and
only `settled` can take an entry off the list.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import socket
import stat
import subprocess
import tempfile
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import shell, text

if TYPE_CHECKING:
    from .actions import Library
    from .entry import Entry

MARK = "Settled, found without the user: "
MOST_BYTES = 1_000_000
_REPO = r"(?:github|forgejo):[A-Za-z0-9_][\w.-]*/[A-Za-z0-9_][\w.-]*"
_VERSION = r"\d+(?:\.\d+){0,3}"
_TOOL = r"[a-z0-9][a-z0-9_-]{0,63}"
_HOST = r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}"
_USERS_OWN = ("decide", "look", "sign", "session")  # only the user can say that these are done
_PROOF = ("release", "installed", "file", "action_check")  # what the step brings about, seen directly
FORMS = ('{"item_closed": 12}; {"pull_request": "github:owner/name#12"}, with "is": "closed" if closing it is enough; '
         'these two only mark the entry, unless "proves" says why this shows that the step was done; '
         '{"release": "github:owner/name", "at_least": "1.2.0"}, with "tag_prefix" if tags have one other than v; '
         '{"installed": "uv-tool", "at_least": "1.2.0", "host": "workstation"}; '
         '{"file": "~/status.json", "host": "workstation"}, with "json": "/disk/ok" and "equals": true for a value in it; '
         '{"action_check": true} for the check of its own action; or {"cannot_check": "why no program can tell"}')


def parse(value: Any, *, has_action: bool = False, stored: bool = False) -> list[dict[str, Any]]:
    """The conditions, all of which must hold. Raises ValueError with words for the author.

    Blanks from the example are refused, but a `stored` entry with one stays readable.
    """
    blank = r"\s*" if stored else r"\s*(?:<[^<>]+>)?\s*"
    rows = value if isinstance(value, list) else [value]
    if not 1 <= len(rows) <= 4:
        raise ValueError("needs one to four conditions")
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("needs a JSON object")
        kind = next((k for k in ("item_closed", "pull_request", "release", "installed", "file", "action_check",
                                 "cannot_check") if k in row), None)
        rules: dict[str, Any] = {
            "item_closed": {"item_closed": int, "proves?": r"(?s).{1,300}"},
            "pull_request": {"pull_request": _REPO + r"#[1-9]\d{0,8}", "is?": "merged|closed", "proves?": r"(?s).{1,300}"},
            "release": {"release": _REPO, "at_least": _VERSION, "tag_prefix?": r"[\w./@+-]{0,60}"},
            "installed": {"installed": _TOOL, "at_least": _VERSION, "host": _HOST},
            "file": {"file": r"(?:~/|/)[^\x00-\x1f\x7f]{1,500}", "host": _HOST, "json?": r"(?:/[^/\x00-\x1f\x7f]{1,100}){1,10}",
                     "equals?": object},
            "action_check": {"action_check": bool},
            "cannot_check": {"cannot_check": r"(?s).{1,300}"},
        }.get(kind or "", {})
        if not rules:
            raise ValueError("has none of the known forms")
        needed = {k for k in rules if not k.endswith("?")}
        if not needed <= set(row) <= {k.rstrip("?") for k in rules}:
            raise ValueError(f"with {kind} needs exactly " + ", ".join(sorted(rules)).replace("?", " (optional)"))
        for name, rule in rules.items():
            given = row.get(name.rstrip("?"))
            if name.endswith("?") and name[:-1] not in row or rule is object:
                continue
            if rule is int:
                fine = type(given) is int and 1 <= given < 2 ** 53
            elif rule is bool:
                fine = given is True and has_action
            else:
                fine = isinstance(given, str) and re.fullmatch(rule, given) is not None and \
                    text.clean(given, multiline=True) == given and not re.fullmatch(blank, given)
            if not fine:
                raise ValueError(f"has a `{name.rstrip('?')}` that does not fit")
        if ("json" in row) != ("equals" in row):
            raise ValueError("with `json` also needs `equals`, and the reverse")
        if "equals" in row and (type(row["equals"]) not in (str, int, bool) or len(str(row["equals"])) > 100):
            raise ValueError("`equals` must be a short text, a whole number, true or false")
        if kind == "cannot_check" and len(rows) > 1:
            raise ValueError("cannot have cannot_check beside other conditions")
    return [dict(row) for row in rows]


def describe(row: dict[str, Any]) -> str:
    return _describe(row) + (f", and its author says why that proves it: {row['proves']}" if "proves" in row else "")


def _describe(row: dict[str, Any]) -> str:
    if "item_closed" in row:
        return f"work item {row['item_closed']} is closed"
    if "pull_request" in row:
        return f"pull request {row['pull_request']} is {row.get('is', 'merged')}"
    if "release" in row:
        return f"{row['release']} has release {row.get('tag_prefix', '')}{row['at_least']} or later"
    if "installed" in row:
        return f"{row['installed']} {row['at_least']} or later is installed on {row['host']}"
    if "file" in row:
        return f"{row['file']} on {row['host']} " + (
            f"has {json.dumps(row['equals'])} at {row['json']}" if "json" in row else "exists")
    if "action_check" in row:
        return "the check of its reviewed action passes"
    return f"no program can tell: {row['cannot_check']}"


# The sources

@dataclass
class Answer:
    state: str
    words: str
    effect: str = ""  # what a reviewed action does, in its own words
    seen: str = ""    # and what its check saw


def is_here(host: str) -> bool:
    return host.split(".")[0].casefold() == socket.gethostname().split(".")[0].casefold()


def _numbers(version: str) -> tuple[int, ...]:
    if not re.fullmatch(_VERSION, version):
        raise ValueError("not a plain version")
    parts = [int(p) for p in version.split(".")]
    return tuple(parts + [0] * (4 - len(parts)))


class Sources:
    """The outside world, read only. Tests put a stand-in here."""

    def __init__(self, library: Library | None = None, seconds: float = 15) -> None:
        self.library, self.seconds = library, seconds

    def forge(self, repo: str, path: str) -> Any:
        from ci_wake import forgejo_reader, github_reader
        kind, _, slug = repo.partition(":")
        if kind == "github":
            return github_reader(slug, lambda: self.seconds)(path)
        from ci_wake import FORGEJO_URL
        web = os.environ.get("AGENTOPS_FORGEJO_URL", FORGEJO_URL).rstrip("/")
        return forgejo_reader(web, slug, lambda: self.seconds)(path)

    def item(self, number: int) -> str:
        """The status of a work item, read the way the list itself is: with the profile of the settings."""
        config = self.library.config if self.library else None
        repo = config.store_repo if config else "agentops"
        env = {k: v for k, v in os.environ.items() if not k.startswith("SPRINTCTL_")}
        env["SPRINTCTL_BACKEND"] = "served"
        env["SPRINTCTL_VUORO_PROFILE"] = (config.profile if config else "") or os.environ.get("AGENTOPS_VUORO_PROFILE", "")
        with tempfile.TemporaryDirectory() as base:
            place = Path(base) / repo  # sprintctl compares the name of the directory
            place.mkdir()
            done = subprocess.run(["sprintctl", "--repo-id", repo, "--allow-markerless-nonlocal", "item", "show",
                                   "--id", str(number), "--json"], cwd=place, env=env, capture_output=True,
                                  stdin=subprocess.DEVNULL, timeout=self.seconds, check=True)
        found = json.loads(done.stdout)["item"]
        if found["id"] != number:
            raise ValueError("another item")
        return str(found["status"])

    def installed(self, name: str) -> str | None:
        from tool_updates import installed, uv_dirs
        found = installed(name, uv_dirs()[0])
        if found and not found.version:
            raise ValueError("no version")
        return found.version if found else None

    def file(self, path: str, *, content: bool) -> bytes | None:
        """What a file holds, or None if it is not there. Never waits for a pipe or a device."""
        place = Path(path).expanduser()
        try:
            if not content:
                place.stat()
                return b""
            fd = os.open(place, os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC)
        except (FileNotFoundError, NotADirectoryError):
            return None
        with os.fdopen(fd, "rb") as handle:
            facts = os.fstat(handle.fileno())
            if not stat.S_ISREG(facts.st_mode) or facts.st_size > MOST_BYTES:
                raise ValueError("not a small regular file")
            return handle.read(MOST_BYTES)


def _ask(row: dict[str, Any], entry: Entry, sources: Sources) -> Answer:
    def answer(holds: bool, seen: str = "") -> Answer:
        return Answer("settled" if holds else "open", describe(row) if holds else seen or f"not yet: {describe(row)}")

    if "host" in row and not is_here(row["host"]):
        return Answer("unknown", f"it can only be seen on {row['host']}")
    if "item_closed" in row:
        return answer(sources.item(row["item_closed"]) == "done")
    if "pull_request" in row:
        repo, _, number = row["pull_request"].partition("#")
        found = sources.forge(repo, f"pulls/{number}")
        if found["number"] != int(number) or found["state"] not in ("open", "closed") or type(found["merged"]) is not bool:
            raise ValueError("unexpected answer")
        if found["state"] == "closed" and not found["merged"] and row.get("is", "merged") == "merged":
            return Answer("odd", f"pull request {row['pull_request']} was closed without a merge")
        return answer(found["state"] == "closed")
    if "release" in row:
        size = "per_page" if row["release"].startswith("github:") else "limit"
        prefixes = [row["tag_prefix"]] if "tag_prefix" in row else ["v", ""]
        best = _numbers(row["at_least"])
        for release in sources.forge(row["release"], f"releases?{size}=50"):
            if release["draft"] is not False or release["prerelease"] is not False:
                continue
            for prefix in prefixes:
                version = release["tag_name"].removeprefix(prefix)
                if release["tag_name"].startswith(prefix) and re.fullmatch(_VERSION, version) and _numbers(version) >= best:
                    return answer(True)
        return answer(False)
    if "installed" in row:
        version = sources.installed(row["installed"])
        return answer(version is not None and _numbers(version) >= _numbers(row["at_least"]))
    if "file" in row:
        data = sources.file(row["file"], content="json" in row)
        if data is None or "json" not in row:
            return answer(data is not None)
        value = json.loads(data)
        for part in row["json"].split("/")[1:]:
            value = value[int(part)] if isinstance(value, list) else value[part]
        return answer(type(value) is type(row["equals"]) and value == row["equals"])
    if "action_check" in row:
        from . import actions  # which itself needs entry.py, and that needs this file
        if sources.library is None or not entry.action:
            raise ValueError("no action")
        ready = sources.library.prepare(entry.action)
        if not ready.action.auto_check:
            return Answer("unknown", "its action does not allow the check to run by itself")
        outcome = actions.check(ready)
        said = outcome.detail or ("the check passes" if outcome.state == "done" else outcome.state)
        return Answer({"done": "settled", "not-done": "open"}.get(outcome.state, "unknown"),
                      f"the check of its reviewed action says: {said} ({ready.source()})", ready.what(), said)
    return Answer("unknown", describe(row))


def within(seconds: float, work: Callable[[], Any]) -> Any:
    """The result of `work`, or TimeoutError. A file on a dead network drive cannot be interrupted, only left."""
    box: list[Any] = []

    def go() -> None:
        try:
            box.append((True, work()))
        except BaseException as exc:  # noqa: BLE001 - handed to the caller below
            box.append((False, exc))

    thread = threading.Thread(target=go, daemon=True)
    thread.start()
    thread.join(seconds)
    if not box:
        raise TimeoutError
    fine, value = box[0]
    if not fine:
        raise value
    return value


def conditions(entry: Entry) -> list[dict[str, Any]]:
    """What its author named, or else the check of its reviewed action."""
    return entry.done_when or ([{"action_check": True}] if entry.action else [])


def ask(entry: Entry, sources: Sources) -> Answer:
    """All conditions of an entry together."""
    rows = conditions(entry)
    if not rows:
        return Answer("unknown", "its author did not say how to tell")
    answers = []
    for row in rows:
        try:
            limit = 200 if "action_check" in row else sources.seconds + 5  # a reviewed check has its own limit
            answers.append(within(limit, lambda row=row: _ask(row, entry, sources)))
        except TimeoutError:
            answers.append(Answer("unknown", f"no answer in time: {describe(row)}"))
        except (Exception, SystemExit) as exc:  # a source that fails says nothing about the entry
            answers.append(Answer("unknown", f"could not be read ({type(exc).__name__}): {describe(row)}"))
    for state in ("odd", "open", "unknown"):
        some = [a for a in answers if a.state == state]
        if some:
            return Answer(state, "; ".join(a.words for a in some))
    return Answer("settled", "; ".join(a.words for a in answers), *next(((a.effect, a.seen) for a in answers if a.effect), ()))


# What follows from it

@dataclass
class Verdict:
    settled: str = ""  # the evidence, if a program may take it off the list
    doubt: str = ""    # why the user and its author should look again
    unknown: str = ""  # what could not be read


def busy(entry: Entry) -> bool:
    """The user is in the middle of it, or said that it stays."""
    return bool(entry.started or entry.failed or entry.left or entry.open_question or entry.kept or entry.begun)


def may_leave(entry: Entry) -> bool:
    """The one rule for an entry whose conditions hold: may a program take it off, or only mark it?

    A merged pull request or a closed work item is about other work. It counts only if the
    author said why it shows that this step was done.
    """
    return (entry.kind not in _USERS_OWN and not busy(entry) and not entry.blanks
            and any("proves" in row or any(kind in row for kind in _PROOF) for row in conditions(entry)))


def conclude(entry: Entry, answer: Answer) -> Verdict:
    """What an answer means for the entry, without asking anything else."""
    if answer.state == "settled" and may_leave(entry):
        return Verdict(settled=f"{answer.effect} {answer.words}".strip())
    if answer.state in ("settled", "odd"):
        return Verdict(doubt=f"Probably no longer needed: {answer.words}.")
    return Verdict()


def judge(entry: Entry, sources: Sources) -> Verdict:
    answer = ask(entry, sources)
    verdict = conclude(entry, answer)
    if verdict.settled or verdict.doubt:
        return verdict
    unknown = answer.words if answer.state == "unknown" and "cannot_check" not in str(entry.done_when) else ""
    # A closed work item is a reason to look again, not proof.
    default = sources.library.config.default_item if sources.library else None
    items = [i for i in entry.items if i != default][:8]
    try:
        if items and all(within(sources.seconds + 5, lambda i=i: sources.item(i)) == "done" for i in items):
            return Verdict(doubt=f"Probably no longer needed: work item {', '.join(map(str, items))} is closed.",
                           unknown=unknown)
    except (Exception, SystemExit):
        unknown = unknown or "the work item could not be read"
    due = review_by(entry)
    if text.now() > due:
        return Verdict(doubt=f"Perhaps out of date: its author has not confirmed it since "
                             f"{text.day(due - timedelta(days=entry.fresh_days))}.", unknown=unknown)
    return Verdict(unknown=unknown)


def review_by(entry: Entry) -> Any:
    """Until when the last confirmation by the author holds."""
    return text.parse_time(entry.precondition["checked_at"]) + timedelta(days=entry.fresh_days)


def sweep(store: Any, sources: Sources, *, record: bool = True) -> list[tuple[str, Entry, str]]:
    """Look at every open entry once. Rows are (what, entry, words); `failed` means that it was not recorded."""
    from .store import StoreError, Unreachable
    found = store.load().entries
    with ThreadPoolExecutor(4) as pool:
        verdicts = list(pool.map(lambda e: judge(e, sources), found))
    rows: list[tuple[str, Entry, str]] = []
    for entry, verdict in zip(found, verdicts):
        old = (entry.doubt or {}).get("reason", "")
        # What could not be read this time says nothing against an earlier mark.
        doubt = verdict.doubt or (old if verdict.unknown else "")
        try:
            if verdict.settled:
                if record:
                    store.settle(entry, verdict.settled)
                rows.append(("settled", entry, verdict.settled))
                continue
            if doubt != old:
                if record:
                    store.mark(entry, doubt)
                rows.append(("marked" if doubt else "cleared", entry, doubt or old))
        except Unreachable:
            raise
        except StoreError as exc:
            if exc.code not in ("revision-conflict", "request-not-open", "changed"):  # someone else was quicker
                rows.append(("failed", entry, str(exc)))
        if verdict.unknown:
            rows.append(("unknown", entry, verdict.unknown))
    if record:
        store.save_copy(store.load().waiting)
    return rows


# Whether the steps can work here

_BUILTIN = set("cd echo export read test [ [[ printf source . eval exec set unset alias type command true false exit "
               "wait umask trap local declare let shift return builtin pushd popd ulimit hash jobs fg bg kill time !".split())
_COMPOUND = re.compile(r"(?:^|[\s;&|(])(?:if|for|while|until|case|function|select)\s|[{`]|<<|\$\(|\(\)")


def dry_check(entry: Entry, seconds: float = 3) -> list[str]:
    """What the steps need and is not here; nothing if that cannot be told in time."""
    try:
        return within(seconds, lambda: _missing(entry))
    except Exception:  # noqa: BLE001 - a hint must never stop the entry from opening
        return []


def _missing(entry: Entry) -> list[str]:
    """Folders, programs and variables that the steps name and that are not here. Nothing runs.

    It reads simple commands only and keeps silent where it is not sure.
    """
    host, folder = entry.where["host"], entry.where["directory"]
    if host not in ("-", "localhost") and not is_here(host):
        return []
    found: list[str] = []
    try:
        base = Path.home() if folder == "-" else Path(folder).expanduser()
    except RuntimeError:  # ~name of a user who does not exist
        return [f"The folder {folder} is not here."]
    if folder != "-" and not base.is_dir():
        found.append(f"The folder {folder} is not here.")
    given: set[str] = set()
    made = False  # a step that makes something may make what a later one needs
    for step in entry.steps or [{"run": entry.open}]:
        command = step.get("run", "")
        # A value that an earlier step gives is asked for or filled in when the user gets there.
        found += [f"The variable {name[1:]} has no value here." for name in shell.missing(command)
                  if name.startswith("$") and name[1:] not in given]
        given |= {step["gives"]["name"]} if step.get("gives") else set()
        if _COMPOUND.search(command):
            made = True
            continue
        if re.search(r"\b(?:install|clone|mkdir|build|make|unzip|tar|curl|wget|cp|mv|ln)\b", command):
            made = True
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|()<>")
        lexer.whitespace_split = True
        try:
            words = list(lexer)
        except ValueError:
            continue
        first = True
        for number, word in enumerate(words):
            if re.fullmatch(r"[;&|()]+", word):
                first = True
                continue
            if not first or re.match(r"[A-Za-z_]\w*=", word) or word in ("sudo", "env", "nohup"):
                continue
            if first and word.startswith("-"):  # options of sudo or env: not worth guessing
                first = False
                continue
            first = False
            if word == "cd" and number + 1 < len(words):
                target = words[number + 1]
                if re.fullmatch(r"[\w./~ -]+", target) and target != "-" and not made \
                        and not (base / Path(target).expanduser()).is_dir():
                    found.append(f"The folder {target} is not here.")
                made = True  # later words are relative to another folder
            elif re.fullmatch(r"[\w./~+-]+", word) and word not in _BUILTIN:
                here = (base / Path(word).expanduser()).exists() if "/" in word else shutil.which(word) is not None
                if not here and not made:
                    found.append(f"The program {word} is not here.")
    return list(dict.fromkeys(found))[:6]


# The timer

UNIT = "agentops-todo-sweep"


def timer(what: str, program: Path) -> list[str]:
    """Install, remove or show the user timer. Returns what to tell the user."""
    folder = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd" / "user"
    files = {folder / f"{UNIT}.service": f"""[Unit]
Description=Look which entries of agentops todo are settled

[Service]
Type=oneshot
ExecStart="{program}" todo sweep
Environment="PATH={':'.join(p for p in os.environ.get('PATH', '').split(':') if p.startswith('/') and not p.startswith('/nix/store/'))}"
TimeoutStartSec=600
Nice=10
""", folder / f"{UNIT}.timer": """[Unit]
Description=Look every hour which entries of agentops todo are settled

[Timer]
OnCalendar=hourly
RandomizedDelaySec=5min
Persistent=true

[Install]
WantedBy=timers.target
"""}

    def systemctl(*words: str, check: bool = True) -> str:
        done = subprocess.run(["systemctl", "--user", *words], capture_output=True, text=True, check=False, timeout=30)
        if check and done.returncode:
            raise OSError(f"systemctl --user {words[0]} failed: {text.clean(done.stderr).strip()[:300]}")
        return done.stdout.strip()

    if what == "install":
        if any(part.endswith(".worktrees") for part in program.parts):
            raise OSError("this is a worktree, which will go away; install the timer from the main checkout")
        folder.mkdir(parents=True, exist_ok=True)
        for path, body in files.items():
            path.write_text(body, encoding="utf-8")
        systemctl("daemon-reload")
        systemctl("enable", "--now", f"{UNIT}.timer")
        return ["The list is now looked through every hour.", "Way back: agentops todo timer remove"]
    if what == "remove":
        systemctl("disable", "--now", f"{UNIT}.timer", check=False)
        for path in files:
            path.unlink(missing_ok=True)
        systemctl("daemon-reload")
        return ["The timer is removed. The list and its entries stay as they are."]
    state = systemctl("is-active", f"{UNIT}.timer", check=False) or "unknown"
    return [f"Timer: {state}" if any(p.exists() for p in files) else "Timer: not installed",
            *(["Install it with: agentops todo timer install"] if state != "active" else
              [systemctl("list-timers", f"{UNIT}.timer", "--no-pager", check=False)])]
