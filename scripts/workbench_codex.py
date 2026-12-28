#!/usr/bin/env python3
"""Which Codex thread a terminal window shows, for `agentops workbench`.

Not a command of its own. Since 0.180 the Codex terminal program is only a client: its
threads run in a detached ``codex app-server`` daemon, so neither the hooks nor the
process under a window name the thread. Measured on 0.180.0 (2026-12-28):

* Who has a thread loaded holds ``thread-writer-locks/<id>.lock`` open (and its rollout,
  once there is one): the daemon in ``app-server-daemon/daemon.pid``, or the client itself
  with ``--no-daemon``. A thread on screen is always loaded; after ``/new``, ``/resume`` or
  ``/fork`` the one before stays loaded for a while.
* The window title is ``<name> | <folder>``, or only the folder while the thread has no
  message. The folder is that of the thread's repository, else its own; both parts are
  shortened with ``...``, white space is collapsed and format characters are dropped. In
  front there may be a spinner, or ``[ ! ] Action Required | ``. It follows a rename and a
  switch of threads at once.

So the thread is the one loaded thread whose name and folder fit the title. If several
fit, none is taken. The command line is not evidence when loaded threads can be seen: it
still names the thread the client was started with after the user moved on.

Read-only, and from the thread table only ids, names, folders and origin.
"""
from __future__ import annotations

import json
import os
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import workbench as wb

HELD = re.compile(r"/thread-writer-locks/([^/]+)\.lock$"
                  r"|/rollout-[^/]*?-([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\.jsonl$")
ASKS = re.compile(r"^\[ [!.] \] Action Required(?: \| )?")


@dataclass(frozen=True)
class Match:
    session: str | None = None
    candidates: tuple[str, ...] = ()  # the threads it could be, when they cannot be told apart
    why: str | None = None  # what to tell the user when a thread is there but not known


@dataclass(frozen=True)
class Row:
    id: str
    name: str = ""
    folder: str = ""
    talk: bool = False  # has a conversation; without one there is nothing to resume
    parent: str | None = None  # of a side chat: the thread it belongs to


def plain(text: str) -> str:
    text = " ".join(text.split())
    return "".join(c for c in text if unicodedata.category(c)[0] != "C")


def bare(title: str) -> str:
    """The title without its spinner or call for approval."""
    if "\u2800" <= title[:1] <= "\u28ff":
        title = title[1:]
    return plain(ASKS.sub("", title.strip()))


def part_fits(shown: str, full: str) -> bool:
    full = plain(full)
    return shown == full or (len(shown) > 3 and shown.endswith("...") and full.startswith(shown[:-3]))


def folder_names(folder: str) -> set[str]:
    path = Path(folder)
    root = next((p for p in (path, *path.parents) if (p / ".git").exists()), path)
    return {root.name, path.name} - {""}


def fits(title: str, row: Row) -> bool:
    folders = folder_names(row.folder)
    if not row.name:
        return any(part_fits(title, f) for f in folders)
    # The name may hold " | " itself, so every place to divide the title is tried.
    cuts = [m.start() for m in re.finditer(r"(?= \| )", title)]
    return any(part_fits(title[:at], row.name) and any(part_fits(title[at + 3:], f) for f in folders) for at in cuts)


class Codex:
    """One look at the Codex of this user; make a new one for the next look."""

    def __init__(self, home: Path, proc: Path = Path("/proc")):
        self.home, self.proc = home.resolve(), proc
        self.subagents: set[str] = set()  # of the ids last read
        self._daemon: set[str] | None = None

    def match(self, pid: int, argv: list[str], title: str, hint: str | None = None) -> Match:
        """``hint`` is what a hook or the command line says, for a Codex whose loaded threads cannot be seen."""
        links = self.links(pid)
        screen = [x for x in links if "/log/tui/" in x]  # only the terminal program has this open
        if any(not x.startswith(f"{self.home}/") for x in screen):
            return Match()  # a Codex with another CODEX_HOME: not in this store
        loaded = self.held(links)
        if not loaded and not any(a == "--no-daemon" or a.split("=")[0] == "--remote" for a in argv):
            loaded = self.daemon()
        text = bare(title)
        if not loaded:
            return self.from_hint(hint, text)
        rows = self.rows(loaded) or {}
        fitting = [r for r in rows.values() if fits(text, r)]
        # A thread without a row has no message yet; its folder is not known, so it may be the one shown.
        fresh = " | " not in text and bool(loaded - self.subagents - set(rows))
        known = {r.parent or r.id for r in fitting if r.talk}
        if len(known) == 1 and len(fitting) == 1 and not fresh:
            return Match(known.pop())
        if known:
            return Match(None, tuple(sorted(known)), "other open threads have the same name and folder")
        if fitting or fresh or not screen or self.is_folder(pid, text):
            return Match()  # nothing said yet, a picker, or not the terminal program
        return Match(None, (), "its title names no open thread")

    def from_hint(self, hint: str | None, text: str) -> Match:
        if not hint or not wb.SAFE_ID.match(hint):
            return Match()
        rows = self.rows({hint})
        if rows is None:
            return Match(hint)  # no store to check it against
        row = rows.get(hint)
        if not row or (row.name and text and not fits(text, row)):
            return Match()  # a name instead of an id, or the user has moved on
        return Match(row.parent or row.id)

    def is_folder(self, pid: int, text: str) -> bool:
        try:
            return any(part_fits(text, f) for f in folder_names(os.readlink(self.proc / str(pid) / "cwd")))
        except OSError:
            return False

    # --- What is loaded -----------------------------------------------------

    def links(self, pid: int) -> list[str]:
        out = []
        try:
            for fd in os.scandir(self.proc / str(pid) / "fd"):
                try:
                    out.append(os.readlink(fd.path))
                except OSError:
                    continue  # closed meanwhile
        except OSError:
            pass
        return out

    def held(self, links: Iterable[str]) -> set[str]:
        found = (HELD.search(x) for x in links if x.startswith(f"{self.home}/"))
        return {i for m in found if m and wb.SAFE_ID.match(i := m[1] or m[2])}

    def daemon(self) -> set[str]:
        if self._daemon is None:
            try:
                pid = int(json.loads((self.home / "app-server-daemon/daemon.pid").read_text())["pid"])
                self._daemon = self.held(self.links(pid))
            except (OSError, ValueError, KeyError, TypeError):
                self._daemon = set()
        return self._daemon

    # --- Store --------------------------------------------------------------

    def rows(self, ids: set[str]) -> dict[str, Row] | None:
        """The threads among ``ids`` a window can be about; None without a store."""
        try:
            conn = wb.codex_db(self.home, lambda _: None)
        except wb.StoreMissing:
            return None
        try:
            have = wb.columns(conn, "threads")
            name = "name" if "name" in have else "NULL"
            first = "first_user_message" if "first_user_message" in have else "NULL"
            talk = " or ".join(f"coalesce({c}, '') <> ''" for c in (name, "title", first))
            more = ", ".join(c if c in have else "NULL" for c in ("thread_source", "attached_thread_parent_id"))
            found = conn.execute(f"select id, source, {name}, cwd, {talk}, {more} from threads "
                                 f"where id in ({','.join('?' * len(ids))})", sorted(ids)).fetchall()
        finally:
            conn.close()
        self.subagents = {r[0] for r in found if wb.codex_entry(r[1]) == "subagent"}
        return {tid: Row(tid, name or "", cwd or "", bool(said), parent if kind == wb.CODEX_SIDE_CHAT else None)
                for tid, _, name, cwd, said, kind, parent in found if tid not in self.subagents}


def recent(home: Path, since: float, limit: int) -> set[str]:
    """The ids of the terminal threads last used, back to ``since``."""
    try:
        conn = wb.codex_db(home, lambda _: None)
    except wb.StoreMissing:
        return set()
    try:
        have = wb.columns(conn, "threads")
        more = ", ".join(c if c in have else "NULL" for c in ("originator", "thread_source", "archived", "name"))
        out: set[str] = set()
        for tid, source, title, origin, kind, archived, name in conn.execute(
                f"select id, source, substr(title, 1, 1), {more} from threads "
                "where updated_at >= ? order by updated_at desc", (int(since),)):
            if len(out) == limit:
                break
            if wb.codex_entry(source, origin, kind) == "cli" and (name or title) and not archived:
                out.add(tid)
        return out
    finally:
        conn.close()
