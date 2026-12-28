#!/usr/bin/env python3
"""Index the agent threads of Codex, Claude Code and OpenCode and reopen one in kitty: `agentops workbench`.

The unit of work is the thread, not the terminal window. This reads each tool's own
session store, read-only, and lists the threads newest activity first; ``open`` starts
kitty in the thread's folder with that tool's resume command, or focuses the window
the thread is already open in. The rest are rofi menus over the same list. It owns no
agent behaviour; the one thing it records is which threads had a window (``save``).

  agentops workbench list [--days N] [--json]    threads active in the last N days (7)
  agentops workbench presence                   bounded session metadata for this host
  agentops workbench fleet [--host ALIAS]        local and explicitly selected SSH hosts
  agentops workbench open <tool>:<id>            focus its window, or reopen it in kitty
  agentops workbench pick                        choose a thread, then open it
  agentops workbench menu                        pick, plus rows for the three below
  agentops workbench resume [--all]              reopen the last desktop session's windows
  agentops workbench new [--folder D --tool T]   start an agent in a project folder
  agentops workbench wrap                        close the agent windows that are done
  agentops workbench save                        record the open windows (run by a timer)

One adapter per tool; a store that cannot be read is reported on stderr and the
others are still listed. Stores (environment overrides in brackets):

* codex     ``~/.codex/state_*.sqlite`` threads table [CODEX_HOME]; the state comes
            from the tail of the thread's rollout file.
* claude    ``~/.claude/projects/*/<id>.jsonl`` transcripts [CLAUDE_CONFIG_DIR].
* opencode  ``~/.local/share/opencode/opencode.db`` [XDG_DATA_HOME].

SQLite stores are opened with ``mode=ro`` (``immutable=1`` if that fails, which can
miss the newest writes); transcripts are read at head and tail only. The state column
is coarse: ``working`` a turn is open with activity in the last 10 minutes,
``stalled`` a turn is open but quiet (window closed, crashed, waiting on an approval
or a long command), ``idle`` the agent ended its turn, ``interrupted``, ``failed``
(OpenCode only) or ``unknown``. ``+ci`` marks a thread a pending ``agentops ci-wake``
waiter will wake. Subagent, child and non-interactive threads are hidden unless
``--hidden``; archived ones unless ``--archived``.

Windows, workspaces, launching, resume, new and wrap live in workbench_desk.py and
workbench_day.py, the matching of Codex windows in workbench_codex.py. They need
Hyprland; without it the list still works and ``open`` starts kitty directly.

Exit status: 0 ok, 1 nothing chosen or nothing to do, 2 usage error or thread not found.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
import unicodedata
import urllib.parse
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Mapping

from opencode_binary import host_opencode
from workbench_desk import Desk
import workbench_presence as presence

TOOLS = ("codex", "claude", "opencode")
RESUME = {
    "codex": ["codex", "resume"],
    "claude": ["claude", "--resume"],
    "opencode": ["opencode", "--session"],
}
ACTIVE_SECONDS = 600  # an open turn with activity this recent counts as working
HEAD_BYTES = 64 * 1024
TAIL_BYTES = 256 * 1024
TAIL_GROWTH = (TAIL_BYTES, 2 << 20, 16 << 20)  # one record can be larger than a tail
SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
COMMAND_NAME = re.compile(r"<command-name>\s*([^<]{1,80}?)\s*</command-name>")
LOCAL_COMMAND = re.compile(r"\s*<(?:local-command-[a-z]+|command-name|command-message|command-args)>")
CODEX_SIDE_CHAT = "tui_side_chat"  # its thread_source; it belongs to the thread it was opened from
MENU = ["rofi", "-dmenu", "-i", "-p", "thread", "-no-custom"]


@dataclass
class Thread:
    tool: str
    id: str
    folder: str | None
    title: str
    updated: float  # epoch seconds of the last activity
    state: str = "unknown"
    branch: str | None = None
    entry: str | None = None  # how it was started: cli, desktop, desktop-side, app, exec, ...
    hidden: bool = False  # subagent, child or non-interactive thread
    archived: bool = False
    ci: str | None = None  # target of a pending ci-wake waiter that wakes this thread
    window: str | None = None  # Hyprland address of the window it is open in
    says: str | None = None  # what the agent reported there: working, need, done, parked
    reason: str | None = None  # and why, in its words
    maybe: bool = False  # a window shows this thread or another one like it

    @property
    def key(self) -> str:
        return f"{self.tool}:{self.id}"


@dataclass(frozen=True)
class Stores:
    codex: Path
    claude: Path
    opencode: Path
    ci_wake: Path

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "Stores":
        home = Path(env.get("HOME") or Path.home())
        data = Path(env.get("XDG_DATA_HOME") or home / ".local/share")
        runtime = env.get("XDG_RUNTIME_DIR") or f"/tmp/agentops-{os.getuid()}"
        return cls(
            codex=Path(env.get("CODEX_HOME") or home / ".codex"),
            claude=Path(env.get("CLAUDE_CONFIG_DIR") or home / ".claude"),
            opencode=data / "opencode",
            ci_wake=Path(runtime) / "agentops-ci-wake",
        )


class StoreMissing(Exception):
    """The tool's store is not on this machine: not an error, nothing to list."""


# ---------------------------------------------------------------------------
# Reading helpers
# ---------------------------------------------------------------------------

def clean(text: object, limit: int = 120) -> str:
    """One line of display text: control and format characters (escapes, newlines, bidi) removed."""
    out = "".join(" " if unicodedata.category(c)[0] == "C" or unicodedata.category(c) in ("Zl", "Zp") else c
                  for c in str(text or "")).strip()
    out = re.sub(r"\s{2,}", " ", out)
    return out if len(out) <= limit else out[: limit - 1] + "…"


def _json_lines(blob: bytes) -> list[dict]:
    rows = []
    for line in blob.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue  # a partial line at a cut, or a corrupt one
        if isinstance(row, dict):
            rows.append(row)
    return rows


def head_tail(path: Path, head: int = HEAD_BYTES, tail: int = TAIL_BYTES) -> tuple[list[dict], list[dict]]:
    """JSON records from the start and the end of a JSONL file, never the whole of a large one."""
    with open(path, "rb") as fh:
        size = os.fstat(fh.fileno()).st_size
        first = fh.read(head)
        if size <= head:
            rows = _json_lines(first)
            return rows, rows
        fh.seek(max(head, size - tail))
        last = fh.read()
    return _json_lines(first), _json_lines(last)


def scan_tail(path: Path, decide: Callable[[list[dict]], object]) -> object:
    """decide() over ever larger tails of a JSONL file until it returns something."""
    size = path.stat().st_size
    for nbytes in TAIL_GROWTH:
        _, tail = head_tail(path, head=0, tail=nbytes)
        found = decide(tail)
        if found is not None or nbytes >= size:
            return found
    return None


def open_sqlite(path: Path, warn: Callable[[str], None]) -> sqlite3.Connection:
    """A read-only connection that never writes, migrates or holds a write lock."""
    if not path.is_file():
        raise StoreMissing(str(path))
    base = "file:" + urllib.parse.quote(str(path))
    # mode=ro on a WAL database creates -wal and -shm when they are absent. Absent, there
    # is no WAL content to read and no writer, so the file is read as immutable instead.
    if Path(f"{path}-wal").exists():
        try:
            conn = sqlite3.connect(f"{base}?mode=ro", uri=True, timeout=2)
            conn.execute("select 1 from sqlite_master limit 1").fetchall()
            return conn
        except sqlite3.OperationalError as exc:  # locked, or a -shm it cannot map
            warn(f"{path.name}: read-only open failed ({exc}); reading it as immutable, the newest writes may be missing")
    conn = sqlite3.connect(f"{base}?immutable=1", uri=True)
    conn.execute("select 1 from sqlite_master limit 1").fetchall()
    return conn


def columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"pragma table_info({table})")}


def git_branch(folder: str | None) -> str | None:
    """The checked-out branch read from .git/HEAD; no git process."""
    if not folder:
        return None
    path = Path(folder)
    for candidate in (path, *path.parents):
        dot = candidate / ".git"
        try:
            if dot.is_file():  # a worktree or submodule: "gitdir: <path>"
                text = dot.read_text(encoding="utf-8", errors="replace").strip()
                if not text.startswith("gitdir:"):
                    return None
                gitdir = Path(text[7:].strip())
                dot = gitdir if gitdir.is_absolute() else candidate / gitdir
            elif not dot.is_dir():
                continue
            head = (dot / "HEAD").read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return None
        return head[16:] if head.startswith("ref: refs/heads/") else None
    return None


def turn_state(open_turn: bool | str | None, updated: float, now: float) -> str:
    """open_turn: True a turn is open, False the agent ended it, "interrupted", None unknown."""
    if open_turn is None:
        return "unknown"
    if open_turn == "interrupted":
        return "interrupted"
    if open_turn:
        return "working" if now - updated < ACTIVE_SECONDS else "stalled"
    return "idle"


# ---------------------------------------------------------------------------
# Adapters: (stores, since, ids, now, warn) -> threads. `ids` limits the read to those
# threads (for open), whatever their age; `since` is an epoch lower bound otherwise.
# ---------------------------------------------------------------------------

def codex_db(home: Path, warn: Callable[[str], None]) -> sqlite3.Connection:
    dbs = sorted(home.glob("state_*.sqlite"), key=lambda p: int(re.sub(r"\D", "", p.stem) or 0))
    if not dbs:
        raise StoreMissing(str(home))
    return open_sqlite(dbs[-1], warn)


def codex_threads(stores: Stores, since: float, ids: set[str] | None, now: float,
                  warn: Callable[[str], None]) -> list[Thread]:
    conn = codex_db(stores.codex, warn)
    try:
        have = columns(conn, "threads")
        want = ["id", "rollout_path", "updated_at", "source", "cwd", "title", "archived",
                "git_branch", "first_user_message", "name", "originator", "thread_source"]
        select = ", ".join(c if c in have else f"NULL AS {c}" for c in want)
        if ids is not None:
            marks = ",".join("?" * len(ids))
            rows = conn.execute(f"select {select} from threads where id in ({marks})", sorted(ids))
        else:
            rows = conn.execute(f"select {select} from threads where updated_at >= ? "
                                "order by updated_at desc", (int(since),))
        rows = rows.fetchall()
    finally:
        conn.close()
    threads = []
    for tid, rollout, updated, source, cwd, title, archived, branch, first, name, originator, kind in rows:
        if not SAFE_ID.match(str(tid)):
            continue  # an id we could never pass to a resume command
        if not (name or title or first) and ids is None:
            continue  # no conversation: opened and left, or still being created
        entry = codex_entry(source, originator, kind)
        thread = Thread(
            tool="codex", id=tid, folder=cwd or None,
            title=clean(name or title or first or ""), updated=float(updated or 0),
            branch=branch or None, entry=entry,
            hidden=entry not in ("cli", "app"), archived=bool(archived),
        )
        thread.state = turn_state(codex_open_turn(rollout), thread.updated, now)
        threads.append(thread)
    return threads


def codex_entry(source: str | None, originator: str | None = None, kind: str | None = None) -> str:
    if kind == CODEX_SIDE_CHAT:
        return "side"
    if not source:
        return "cli"  # a schema without the column: treat as interactive rather than hide it
    if source.startswith("{"):
        return "subagent"  # {"subagent": {...}}: guardian reviews, spawned agents
    if source == "vscode" and originator == "codex-tui":
        return "cli"  # a terminal whose thread runs in the shared daemon
    return {"vscode": "app"}.get(source, clean(source, 24))


def codex_open_turn(rollout: str | None) -> bool | str | None:
    if not rollout:
        return None
    try:
        return scan_tail(Path(rollout), codex_last_turn)  # type: ignore[return-value]
    except OSError:
        return None


def codex_last_turn(tail: list[dict]) -> bool | str | None:
    for row in reversed(tail):
        payload = row.get("payload")
        if row.get("type") != "event_msg" or not isinstance(payload, dict):
            continue
        kind = payload.get("type")
        if kind == "task_started":
            return True
        if kind == "task_complete":
            return False
        if kind == "turn_aborted":
            return "interrupted"
    return None


def claude_threads(stores: Stores, since: float, ids: set[str] | None, now: float,
                   warn: Callable[[str], None]) -> list[Thread]:
    root = stores.claude / "projects"
    if not root.is_dir():
        raise StoreMissing(str(root))
    if ids is not None:
        paths = [p for tid in ids if SAFE_ID.match(tid) for p in root.glob(f"*/{tid}.jsonl")]
    else:
        paths = [p for p in root.glob("*/*.jsonl") if SAFE_ID.match(p.stem)]  # subagents sit deeper
    threads = []
    for path in paths:
        try:
            mtime = path.stat().st_mtime
            if ids is None and mtime < since:
                continue
            head, tail = head_tail(path)
            thread = claude_thread(path.stem, head, tail, mtime, now)
            if thread is not None and thread.state == "unknown":
                thread.state = turn_state(scan_tail(path, claude_open_turn), thread.updated, now)
        except OSError as exc:
            warn(f"{clean(path.name, 80)}: {exc.strerror or exc}")
            continue
        if thread is not None:
            threads.append(thread)
    return threads


def claude_thread(sid: str, head: list[dict], tail: list[dict], mtime: float, now: float) -> Thread | None:
    rows = head + tail
    if not any(r.get("type") in ("user", "assistant") for r in rows):
        return None  # no conversation: an opened and abandoned session
    folder = next((r["cwd"] for r in head + tail if isinstance(r.get("cwd"), str)), None)
    entrypoint = next((r["entrypoint"] for r in rows if isinstance(r.get("entrypoint"), str)), None)
    derived = any(r.get("type") == "derived-from" for r in head)
    entry = {"claude-desktop": "desktop", "cli": "cli"}.get(entrypoint or "", clean(entrypoint, 24) or "unknown")
    if derived:
        entry += "-side"
    title = ""
    for kind, key in (("custom-title", "customTitle"), ("ai-title", "aiTitle"), ("agent-name", "agentName")):
        title = next((r[key] for r in reversed(rows) if r.get("type") == kind and r.get(key)), "")
        if title:
            break
    if not title:  # the first typed prompt, past slash-command and hook wrappers
        prompts = [t for r in head if (t := claude_prompt_text(r))]
        title = next((t for t in prompts if not t.lstrip().startswith("<")), "")
        if not title:  # only slash commands: name the first one
            title = next((m.group(1) for t in prompts if (m := COMMAND_NAME.search(t))), "")
    stamps = [r["timestamp"] for r in tail if isinstance(r.get("timestamp"), str)]
    updated = parse_time(stamps[-1]) if stamps else None
    branch = next((r["gitBranch"] for r in reversed(rows)
                   if isinstance(r.get("gitBranch"), str) and r["gitBranch"] not in ("", "HEAD")), None)
    thread = Thread(tool="claude", id=sid, folder=folder, title=clean(title),
                    updated=updated or mtime, branch=branch, entry=entry)
    thread.state = turn_state(claude_open_turn(tail), thread.updated, now)
    return thread


def claude_prompt_text(row: dict) -> str:
    """The text of a user prompt (not a tool result or injected meta message), else ''."""
    if row.get("type") != "user" or row.get("isMeta") or row.get("isSidechain"):
        return ""
    content = (row.get("message") or {}).get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        if any(isinstance(c, dict) and c.get("type") == "tool_result" for c in content):
            return ""
        return " ".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text")
    return ""


def claude_open_turn(tail: list[dict]) -> bool | str | None:
    for row in reversed(tail):
        kind = row.get("type")
        if row.get("isSidechain") or row.get("isMeta"):
            continue
        if kind == "system" and row.get("subtype") == "turn_duration":
            return False
        if kind == "user" and LOCAL_COMMAND.match(claude_prompt_text(row)):
            continue  # /model, /context and the like: no model turn, the previous end stands
        if kind == "assistant":
            stop = (row.get("message") or {}).get("stop_reason")
            return stop != "end_turn"
        if kind == "user":
            text = claude_prompt_text(row) if not row.get("isMeta") else ""
            if "[Request interrupted by user" in text:
                return "interrupted"
            return True
    return None


def opencode_threads(stores: Stores, since: float, ids: set[str] | None, now: float,
                     warn: Callable[[str], None]) -> list[Thread]:
    conn = open_sqlite(stores.opencode / "opencode.db", warn)
    try:
        tables = {r[0] for r in conn.execute("select name from sqlite_master where type='table'")}
        table = "session_v2" if "session_v2" in tables else "session"  # session: OpenCode 1.x
        if table not in tables:
            raise StoreMissing(f"{stores.opencode / 'opencode.db'} has no session table")
        have = columns(conn, table)
        want = ["id", "parent_id", "directory", "title", "time_updated", "time_archived",
                "time_busy", "time_idle", "idle_outcome"]
        select = ", ".join(c if c in have else f"NULL AS {c}" for c in want)
        if ids is not None:
            marks = ",".join("?" * len(ids))
            rows = conn.execute(f"select {select} from {table} where id in ({marks})", sorted(ids))
        else:
            rows = conn.execute(f"select {select} from {table} where time_updated >= ? "
                                "order by time_updated desc", (int(since * 1000),))
        rows = rows.fetchall()
    finally:
        conn.close()
    threads = []
    for sid, parent, folder, title, updated, archived, busy, idle, outcome in rows:
        if not SAFE_ID.match(str(sid)):
            continue
        thread = Thread(tool="opencode", id=sid, folder=folder or None, title=clean(title),
                        updated=(updated or 0) / 1000, entry="tui",
                        hidden=bool(parent), archived=archived is not None)
        if busy and (idle is None or busy > idle):
            thread.state = turn_state(True, thread.updated, now)
        elif outcome == "succeeded":
            thread.state = "idle"
        elif outcome in ("interrupted", "failed"):
            thread.state = outcome
        thread.branch = git_branch(thread.folder)
        threads.append(thread)
    return threads


ADAPTERS: dict[str, Callable[..., list[Thread]]] = {
    "codex": codex_threads,
    "claude": claude_threads,
    "opencode": opencode_threads,
}


def parse_time(value: str) -> float | None:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Index
# ---------------------------------------------------------------------------

def pending_ci(stores: Stores, now: float, coverage: dict[str, str] | None = None) -> dict[str, str]:
    """thread key -> CI target, for ci-wake waiters that have not finished."""
    out: dict[str, str] = {}
    try:
        paths = [path for path in stores.ci_wake.iterdir() if path.suffix == ".json"]
    except FileNotFoundError:
        if coverage is not None:
            coverage['ci-wake'] = 'not-found'
        return out
    except OSError:
        if coverage is not None:
            coverage['ci-wake'] = 'unavailable'
        return out
    if coverage is not None:
        coverage['ci-wake'] = 'observed'
    for path in paths:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            wakes = str(data.get("wakes") or "")
            if data.get("outcome") or ":" not in wakes:
                continue  # finished, or waking a foreground caller rather than a thread
            updated = float(data.get("updated") or data.get("started"))
            if not math.isfinite(updated) or updated < 0 or updated > now + presence.FUTURE_SECONDS:
                raise ValueError('invalid waiter time')
            if now - updated > 86400:
                continue  # a waiter that stopped recording a day ago is not waiting
        except (OSError, ValueError, TypeError, AttributeError, OverflowError):
            if coverage is not None:
                coverage['ci-wake'] = 'partial'
            continue  # bookkeeping only: a bad file must not break the listing
        out[wakes] = clean(data.get("target") or "CI", 80)
    return out


def collect(stores: Stores, *, tools: Iterable[str] = TOOLS, since: float = 0,
            ids: Mapping[str, set[str]] | None = None, hidden: bool = False,
            archived: bool = False, now: float | None = None,
            warn: Callable[[str], None] | None = None,
            coverage: dict[str, str] | None = None) -> list[Thread]:
    now = time.time() if now is None else now
    warn = warn or (lambda msg: print(f"workbench: {msg}", file=sys.stderr))
    threads: list[Thread] = []
    for tool in tools:
        wanted = None if ids is None else ids.get(tool)
        if ids is not None and not wanted:
            continue
        if coverage is not None:
            coverage[tool] = 'observed'

        def report(message):
            if coverage is not None:
                coverage[tool] = 'partial'
            warn(f"{tool}: {message}")

        try:
            found = ADAPTERS[tool](stores, since, wanted, now, report)
        except StoreMissing:
            if coverage is not None:
                coverage[tool] = 'not-found'
            continue
        except Exception as exc:  # noqa: BLE001 - one broken store must not hide the others
            if coverage is not None:
                coverage[tool] = 'unavailable'
            warn(f"{tool}: store unreadable ({type(exc).__name__}: {clean(exc, 200)})")
            continue
        if ids is None:  # file times can be newer than the last activity they hold
            found = [t for t in found if t.updated >= since
                     and (hidden or not t.hidden) and (archived or not t.archived)]
        threads.extend(found)
    ci = pending_ci(stores, now, coverage)
    for thread in threads:
        thread.ci = ci.get(thread.key)
    threads.sort(key=lambda t: t.updated, reverse=True)
    return threads


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

def age(seconds: float) -> str:
    seconds = max(0, int(seconds))
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return f"{seconds // size}{unit}"
    return f"{seconds}s"


def short_folder(folder: str | None, home: str) -> str:
    if not folder:
        return "?"
    text = "~" + folder[len(home):] if home and (folder == home or folder.startswith(home + "/")) else folder
    return clean(text, 60)


def state_label(thread: Thread) -> str:
    # A live report from the window beats what the store's tail suggests.
    state = {"need": "needs you"}.get(thread.says or "", thread.says) or thread.state
    return state + ("+ci" if thread.ci else "")


def table(threads: list[Thread], now: float, home: str) -> str:
    header = ("AGE", "STATE", "TOOL", "ENTRY", "TITLE", "FOLDER", "BRANCH", "THREAD")
    rows = [header] + [(
        age(now - t.updated), state_label(t), t.tool, clean(t.entry, 24), clean(t.title, 48) or "-",
        short_folder(t.folder, home) + ("" if t.folder and os.path.isdir(t.folder) else " (gone)"),
        clean(t.branch or "", 32), t.key,
    ) for t in threads]
    widths = [max(len(r[i]) for r in rows) for i in range(len(header) - 1)]
    return "\n".join("  ".join(c.ljust(w) for c, w in zip(r, widths)) + "  " + r[-1] for r in rows)


def as_json(threads: list[Thread]) -> str:
    out = []
    for t in threads:
        row = asdict(t)
        row["key"] = t.key
        row["updated_iso"] = datetime.fromtimestamp(t.updated, timezone.utc).isoformat()
        row["folder_exists"] = bool(t.folder and os.path.isdir(t.folder))
        row["resume"] = resume_command(t)
        out.append(row)
    return json.dumps(out, indent=2)


def menu_line(thread: Thread, now: float, home: str) -> str:
    branch = f" [{clean(thread.branch, 32)}]" if thread.branch else ""
    reason = f"  ·  {clean(thread.reason, 80)}" if thread.reason else ""
    return (f"{'●' if thread.window else ' '} {age(now - thread.updated):>4}  {state_label(thread):<12} {thread.tool:<8} "
            f"{clean(thread.title, 60) or '-'}{reason}  ·  {short_folder(thread.folder, home)}{branch}  ·  {thread.key}")


# ---------------------------------------------------------------------------
# Open
# ---------------------------------------------------------------------------

def resume_command(thread: Thread) -> list[str]:
    command = [*RESUME[thread.tool], thread.id]
    if thread.tool == "opencode":
        command[0] = host_opencode()
    return command


def launch_command(thread: Thread, terminal: str = "kitty") -> list[str]:
    if not thread.folder:
        raise ValueError(f"{thread.key} records no folder")
    return [terminal, "--directory", thread.folder, *resume_command(thread)]


def parse_key(key: str) -> tuple[str, str]:
    tool, sep, tid = key.partition(":")
    if not sep or tool not in TOOLS or not SAFE_ID.match(tid):
        raise ValueError(f"expected <tool>:<id> with tool one of {', '.join(TOOLS)}, got {key!r}")
    return tool, tid


def open_thread(stores: Stores, key: str, *, dry_run: bool = False,
                spawn: Callable[[list[str]], None] | None = None, desk: Desk | None = None) -> int:
    try:
        tool, tid = parse_key(key)
    except ValueError as exc:
        print(f"workbench: {exc}", file=sys.stderr)
        return 2
    found = collect(stores, tools=[tool], ids={tool: {tid}})
    if not found:
        print(f"workbench: no {tool} thread {tid} in its store", file=sys.stderr)
        return 2
    thread = found[0]
    if desk and not dry_run:
        window = desk.threads().get(thread.key)
        if window:
            desk.focus(window.address)
            print(f"{thread.key} is already open; focused its window")
            return 0
    if not thread.folder or not os.path.isdir(thread.folder):
        print(f"workbench: {thread.key}: folder {clean(thread.folder or '(none recorded)', 200)} no longer exists", file=sys.stderr)
        return 2
    cmd = launch_command(thread)
    if dry_run:
        print(shlex.join(cmd))
        return 0
    for exe in (cmd[0], resume_command(thread)[0]):
        if shutil.which(exe) is None:
            print(f"workbench: {exe} is not on PATH", file=sys.stderr)
            return 2
    (spawn or _spawn)(cmd)
    print(f"opened {thread.key} in {clean(thread.folder, 200)}")
    return 0


def _spawn(cmd: list[str]) -> None:
    subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)


def pick(stores: Stores, threads: list[Thread], menu: list[str], now: float, home: str,
         *, dry_run: bool = False, run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
         desk: Desk | None = None, actions: Mapping[str, Callable[[], int]] | None = None) -> int:
    if not threads and not actions:
        print("workbench: no threads to pick from", file=sys.stderr)
        return 1
    threads = [t for t in threads if t.folder and os.path.isdir(t.folder)]  # cannot be reopened
    if not threads and not actions:
        print("workbench: no thread in the window has a folder that still exists", file=sys.stderr)
        return 1
    lines = [*(actions or {}), *(menu_line(t, now, home) for t in threads)]
    try:
        proc = run(menu, input="\n".join(lines), text=True, capture_output=True)
    except FileNotFoundError:
        print(f"workbench: menu {menu[0]} is not installed", file=sys.stderr)
        return 2
    choice = proc.stdout.strip()
    if proc.returncode != 0 or not choice:
        return 1
    if actions and choice in actions:
        return actions[choice]()
    thread = next((t for t in threads if choice.endswith("  ·  " + t.key)), None)
    if thread is None:
        print("workbench: the menu returned a line that is not in the list", file=sys.stderr)
        return 2
    return open_thread(stores, thread.key, dry_run=dry_run, desk=desk)


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    doc = (__doc__ or "").split("\n\n")
    parser = argparse.ArgumentParser(prog="agentops workbench", description=doc[0],
                                     epilog="\n\n".join(doc[1:]),
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command")

    def window(p: argparse.ArgumentParser) -> None:
        p.add_argument("--days", type=float, default=7, help="activity window in days, 0 for all (default 7)")
        p.add_argument("--tool", action="append", choices=TOOLS, help="only this tool (repeatable)")
        p.add_argument("--hidden", action="store_true", help="include subagent, child and non-interactive threads")
        p.add_argument("--archived", action="store_true", help="include archived threads")
        p.add_argument("--limit", type=int, default=0, help="at most N threads")

    p_list = sub.add_parser("list", help="list threads, newest activity first")
    window(p_list)
    p_list.add_argument("--json", action="store_true", help="JSON rows instead of a table")
    p_presence = sub.add_parser("presence", help="bounded, title-free observation of this host (JSON)")
    presence.options(p_presence)
    p_fleet = sub.add_parser("fleet", help="discover sessions on this host and selected SSH aliases")
    presence.options(p_fleet)
    p_fleet.add_argument("--host", action="append", default=[], help="existing trusted SSH config alias (repeatable)")
    p_fleet.add_argument("--json", action="store_true", help="versioned per-host JSON observations")
    p_open = sub.add_parser("open", help="open a thread in kitty, resumed in its folder")
    p_open.add_argument("key", help="<tool>:<id>, as the THREAD column shows it")
    p_open.add_argument("--dry-run", action="store_true", help="print the command instead of running it")
    def menu(p: argparse.ArgumentParser) -> None:
        p.add_argument("--menu", help=f"menu command reading lines on stdin (default: {shlex.join(MENU)})")
        p.add_argument("--dry-run", action="store_true", help="print the commands instead of running them")

    for name, text in (("pick", "choose a thread from a menu (rofi), then open it"),
                       ("menu", "pick, with rows for resume, new and wrap on top")):
        p = sub.add_parser(name, help=text)
        window(p)
        menu(p)
    p_resume = sub.add_parser("resume", help="reopen the windows of the last desktop session")
    menu(p_resume)
    p_resume.add_argument("--all", action="store_true", help="reopen the preselected threads without asking")
    p_new = sub.add_parser("new", help="start an agent in a project folder")
    menu(p_new)
    p_new.add_argument("--folder", help="skip the folder menu")
    p_new.add_argument("--tool", choices=TOOLS, help="skip the tool menu")
    p_wrap = sub.add_parser("wrap", help="close the agent windows that are done")
    menu(p_wrap)
    sub.add_parser("save", help="record which threads have a window")
    return parser


def main(argv: list[str] | None = None, env: Mapping[str, str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    env = os.environ if env is None else env
    stores = Stores.from_env(env)
    now = time.time()
    home = env.get("HOME", "")
    command = args.command or "list"
    dry_run = getattr(args, "dry_run", False)
    desk = Desk.from_env(env)
    if command in ("presence", "fleet"):
        try:
            request = presence.query(args)
            coverage = {}
            threads = collect(stores, since=now - args.days * 86400 if args.days else 0,
                              hidden=args.hidden, archived=args.archived, now=now,
                              warn=lambda _: None, coverage=coverage)
            windows_observed = bool(desk and desk.mark(threads))
            local = presence.snapshot(threads, coverage, request, now, windows_observed=windows_observed)
            if command == "presence":
                print(json.dumps(local))
                return 0
            allowed_hosts = presence.configured_aliases(Path(home or Path.home())) if args.host else set()
            result = presence.fleet(local, args.host, request, time.time(), allowed_hosts=allowed_hosts)
            print(json.dumps(result, indent=2) if args.json else presence.table(result, time.time(), age))
            return int(any(record['status'] != 'observed' for record in result['hosts']))
        except ValueError as exc:
            print(f"workbench: {exc}", file=sys.stderr)
            return 2
    if command == "open":
        return open_thread(stores, args.key, dry_run=dry_run, desk=desk)
    menu = shlex.split(args.menu) if getattr(args, "menu", None) else MENU
    if command in ("resume", "new", "wrap", "save", "menu"):
        from workbench_day import Day
        if desk is None:
            print("workbench: no running Hyprland found", file=sys.stderr)
            return 2
        day = Day(stores, desk, menu, now, home, env, dry_run=dry_run)
        if command == "save":
            return day.save()
        if command == "resume":
            return day.resume(ask=not args.all)
        if command == "new":
            return day.new(args.folder, args.tool)
        if command == "wrap":
            return day.wrap()
    days = getattr(args, "days", 7)
    threads = collect(stores, tools=getattr(args, "tool", None) or TOOLS,
                      since=now - days * 86400 if days > 0 else 0,
                      hidden=getattr(args, "hidden", False), archived=getattr(args, "archived", False),
                      now=now)
    if desk:
        desk.mark(threads)
        if command == "list":
            for note in desk.notes():
                print(f"workbench: {note}", file=sys.stderr)
    if getattr(args, "limit", 0):
        threads = threads[: args.limit]
    if command == "pick":
        return pick(stores, threads, menu, now, home, dry_run=dry_run, desk=desk)
    if command == "menu":
        return pick(stores, threads, menu, now, home, dry_run=dry_run, desk=desk, actions=day.actions())
    if getattr(args, "json", False):
        print(as_json(threads))
    elif threads:
        print(table(threads, now, home))
    else:
        print("No threads in the window; widen it with --days.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
