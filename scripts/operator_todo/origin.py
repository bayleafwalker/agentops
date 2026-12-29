"""Who is using the list: what the environment and the processes above this one say.

Both are signs, not proof. A program that runs as the same user can start itself where
neither shows, for example through the service manager, or write past this list.
"""
from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from . import text

MARKERS = ("CLAUDECODE", "CLAUDE_CODE_CHILD_SESSION", "CODEX_THREAD_ID", "CODEX_SANDBOX", "AI_AGENT", "OPENCODE")
SESSIONS = {"CLAUDE_CODE_SESSION_ID": "claude", "CODEX_THREAD_ID": "codex"}
_AGENT = re.compile(r"\.?(claude|codex|opencode)(?!-desktop)(?:[-.].*)?")
_SIGNED = re.compile(r"\n\[recorded by (user|author|program)(?:: ([^\n\]]*))?\]\Z")
_FACTS = re.compile(r"\n\[facts: (\{[^\n]*\})\]\Z")
USER, AUTHOR, PROGRAM = "user", "author", "program"
_then: ContextVar[list[str] | None] = ContextVar("then", default=None)


@contextmanager
def recorded_from(chain: list[str]) -> Iterator[None]:
    """What is signed for the user in here was done under these processes, and is only sent now."""
    token = _then.set([str(name) for name in chain])
    try:
        yield
    finally:
        _then.reset(token)


def ancestors() -> list[str]:
    """The names of the processes above this one, nearest first; empty where the system does not tell."""
    names: list[str] = []
    pid = os.getppid()
    while pid > 1 and len(names) < 40:
        try:
            # The name may hold anything, also spaces and brackets.
            name, _, rest = Path(f"/proc/{pid}/stat").read_text(errors="replace").partition(" (")[2].rpartition(") ")
            if name in ("node", "bun", "deno"):  # the program that it runs says more
                words = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
                name = Path(os.fsdecode(words[1])).name if len(words) > 2 else name
            pid = int(rest.split()[1])
        except (OSError, ValueError, IndexError):
            break
        names.append(re.sub(r"[^\w.+-]", "_", text.clean(name))[:20] or "_")
    return names


def agent_in(names: list[str]) -> str:
    return next((m[1] for name in names if (m := _AGENT.fullmatch(name))), "")


def agent_sign() -> str:
    """What says that an agent started this process, or nothing."""
    marker = next((name for name in MARKERS if os.environ.get(name)), "")
    above = "" if marker else agent_in(ancestors())
    return marker or (f"the process {above} above it" if above else "")


def me() -> dict[str, str]:
    """What this session says about itself."""
    name = next((agent for variable, agent in SESSIONS.items() if os.environ.get(variable)), "")
    name = name or ("opencode" if os.environ.get("OPENCODE") else "") or agent_in(ancestors())
    return {"agent": name or ("an agent" if agent_sign() else "no agent"), "session": session()[:64]}


def session() -> str:
    return next((os.environ[name][:200] for name in SESSIONS if os.environ.get(name)), "terminal")


def author(said: dict[str, dict[str, str]], sessions: set[str]) -> str:
    """The author of an entry in one line, by its own word."""
    if "added" in said:
        return f"{said['added']['agent']}, session {said['added']['session']}"
    return "session " + text.clean(", ".join(sorted(sessions)[:2]))


def signed(note: str, who: str, detail: str = "", room: int = 2048, facts: dict[str, Any] | None = None) -> str:
    """The note with a last line that says who recorded it, and from under which processes.

    `facts` is for programs: what was run and how it was checked, without anything that was typed or printed.
    """
    if who == USER:
        then = _then.get()
        detail = " < ".join(ancestors() if then is None else then)
    detail = re.sub(r"[\[\]\n]", "", detail)
    # The end of a long chain is only the system; an agent in it must stay readable.
    if len(detail) > 120:
        above = agent_in(detail.split(" < ")) if who == USER else ""
        detail = detail[:100].rpartition(" < ")[0] + (f" < {above}" if above else "") + " < ..."
    line = f"\n[recorded by {who}" + (f": {detail}" if detail else "") + "]"
    note = note.replace("\n[facts:", "\n(facts:")  # typed text must not pass for them
    if facts:
        line = f"\n[facts: {json.dumps(facts, sort_keys=True)}]" + line
    return note[:room - len(line)] + line


def _numbers(value: Any) -> bool:
    return isinstance(value, list) and len(value) <= 24 and all(type(n) is int and 1 <= n <= 24 for n in value)


def _whole(value: Any) -> bool:
    return type(value) is int and abs(value) < 1000


# The only names that count, each with what its value must be.
_KNOWN: dict[str, Callable[[Any], bool]] = {
    "how": lambda v: v in ("nothing", "action", "decision", "hand", "session"),
    "checked": lambda v: v in ("passed", "failed", "no", "no clear answer"),
    "source": lambda v: isinstance(v, str) and bool(re.fullmatch(r"[\w.-]{1,64}, main at [0-9a-f]{1,40}", v)),
    "at": lambda v: isinstance(v, str) and bool(re.fullmatch(r"step \d{1,2} of \d{1,2}", v)),
    "note": lambda v: v is True, "status": _whole, "option": _whole, "steps": _whole,
    "ran": _numbers, "skipped": _numbers, "failed": _numbers}


def facts(note: str) -> dict[str, Any]:
    """What `signed` was given for programs, as far as it is what that may be; empty for a note without it."""
    signature = _SIGNED.search(note)
    found = _FACTS.search(note[:signature.start()]) if signature else None
    try:
        given = json.loads(found[1]) if found else {}
        return {name: value for name, value in given.items() if name in _KNOWN and _KNOWN[name](value)}
    except (ValueError, TypeError, RecursionError):
        return {}


def unsign(note: str) -> tuple[str, dict[str, str]]:
    """The note itself, and who recorded it: `who`, `detail` and, if one was above the user's list, `agent_above`."""
    found = _SIGNED.search(note)
    if not found:
        return note, {"who": "unknown", "detail": "", "agent_above": ""}
    who, detail = found[1], text.clean(found[2] or "")
    return _FACTS.sub("", note[:found.start()]), {"who": who, "detail": detail,
                                  "agent_above": agent_in(detail.split(" < ")) if who == USER else ""}


def words(by: dict[str, str]) -> str:
    if by["agent_above"]:
        return f"in the user's list, but under a process of {by['agent_above']}: ask the user whether it was them"
    return {USER: "the user, at the terminal", PROGRAM: "a program, without the user",
            AUTHOR: f"an agent: {by['detail']}"}.get(
                by["who"], "not known: recorded before this was kept, or not through this list")
