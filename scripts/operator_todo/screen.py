"""The list, and what every page has in common: one frame, the same keys, and acts that can be taken back.

Text from a request, a repository or a program stands after `| `, or on one row after a name
or number of this tool. The one exception is a command, path or link to copy: it is one unbroken line in plain
ASCII that the terminal may wrap, always after a row of the tool that announces it and, when
it is longer than a row, before one that ends it.
"""
from __future__ import annotations

import os
import queue
import re
import socket
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import actions, origin, question, settled, shell, text, turn
from .actions import ActionError, Library, Outcome, Ready
from .entry import NO_WAY_BACK, NOT_CHECKED, PARTLY, Entry, same_task
from .frame import Command, Field, Piece, Stopped, Terminal, bold, dim, key_rows  # noqa: F401
from .outbox import OVER
from .store import LIMIT, Loaded, Store, StoreError, Unreachable
from .text import quote

if TYPE_CHECKING:
    from .pages import View

KIND_WORDS = {"hands": "by hand", "sign": "sign", "decide": "decide", "sign-in": "sign in", "look": "look",
              "session": "sit down"}
UNREVIEWED = "NOT REVIEWED: an agent wrote these steps. Read each command before you use it."
UNREVIEWED_ONE = "NOT REVIEWED: an agent wrote the command. Read it before you use it."
HOLD = 10.0  # seconds in which an act can be taken back before the server hears of it
AGAIN = 20.0  # seconds after which the open list reads itself again
SOON = 0.5  # seconds without a key, and since the page was drawn, before an Enter that runs or records counts
HELD = 0.1  # seconds; a key that is held down comes again this soon
CHANGED = "This entry changed since you read it. Nothing was run, copied or recorded; go back and look at it again."
PAGE_KEYS = {"k": "up", "j": "down", " ": "page down", "left": "back", "esc": "back", "q": "back", "quit": "back",
             "backspace": "back"}


def agent_session() -> str:
    """Name what says that an agent started this process, if anything does."""
    return origin.agent_sign()


def is_terminal() -> bool:
    try:
        return sys.stdin.isatty() and sys.stdout.isatty() and os.tcgetpgrp(0) == os.getpgrp()
    except OSError:
        return False


@dataclass
class Page:
    head: list[str]
    body: list[str]
    keys: list[tuple[str, str]]
    message: str = ""
    field: Field | None = None
    show: int = -1  # the row of the body that must be on the screen


@dataclass
class Pager:
    """Where a page is scrolled to, and what of it was on the screen."""
    top: int = 0
    up: int = 1
    down: int = 1
    seen: set[tuple] = field(default_factory=set)
    rows: list[tuple] = field(default_factory=list)

    @property
    def whole(self) -> bool:
        return self.seen.issuperset(self.rows)

    def command(self, command: str) -> bool:
        """Whether every part of this command was on the screen, in a window as wide as now."""
        parts = {row for row in self.rows if row[0] == "command" and row[1] == command}
        return bool(parts) and parts <= self.seen


@dataclass
class Act:
    """What the user did, kept here for a moment so that it can be taken back."""
    entry: Entry
    words: str
    what: str  # its name in the store
    args: dict[str, Any]
    leaves: bool  # whether the entry leaves the list with it
    due: float
    typed: str = ""  # a question or report, to be offered again if it does not arrive
    place: dict[str, Any] = field(default_factory=dict)  # where the user was in the steps
    row: dict[str, Any] = field(default_factory=dict)  # as it is in the outbox
    kept: bool = False  # the server did not answer, so it waits in the outbox
    gone: str = ""  # why the entry is not on the list any more, if it was refused for that
    sending: bool = False
    over: threading.Event = field(default_factory=threading.Event)
    trouble: Exception | None = None


class App:
    def __init__(self, store: Store, library: Library, terminal: Terminal | None = None) -> None:
        self.store, self.library, self.term = store, library, terminal or Terminal()
        self.entries: list[Entry] = []
        self.others: list[dict[str, Any]] = []
        self.unreadable: list[dict[str, Any]] = []
        self.left: list[Entry] = []  # left to their authors, who have not taken them yet
        self.news: list[str] = []  # what a program took off, and what could not be recorded
        self.chosen = ""  # the request that the cursor is on
        self.message = ""  # one row above the keys, shown once
        self.pager = Pager()
        self.acts: list[Act] = []
        self.sent: list[Act] = []  # what the server has, to be opened again
        self.held_back: dict[str, Act] = {}  # what this session did and the server has not, by its place in the outbox
        self.moved: set[str] = set()  # put off or left to its author since the list was read
        self._ends: dict[str, str] = {}  # by act: its row in `farewell`, which a later one replaces
        self._heard: set[str] = set()  # acts whose arrival is told
        self.kept = store.outbox.read()  # what waits until the server answers
        self.over: dict[str, str] = {}  # by request: why an entry whose page is open is not on the list any more
        self.watched: Entry | None = None  # the entry whose page is open
        self.gone: set[str] = set()  # requests that ended here, which an older reading may still have
        self.unsent: dict[str, str] = {}  # by request: words of the user that did not arrive
        self.farewell: list[str] = []  # told on the normal screen at the end
        self.read_at: datetime | None = None
        self.fresh = False  # whether the server answered since the list was opened
        self.away = ""  # why the last reading failed
        self.touched = False  # whether a key was pressed
        self._writes = 0
        self._told: list[str] = []  # refused acts that were told, by their number in the outbox
        self._reading = False
        self._asked = 0.0
        self._inbox: queue.Queue[tuple[Callable[..., None], Any, BaseException | None]] = queue.Queue()

    # Reading

    def refresh(self, *, keep: bool = False) -> None:
        """Read the list and wait for it. `keep`: the others keep their numbers and are not checked again."""
        if not keep:
            self.library.forget()
        self.take(self.store.load(), keep=keep)
        if not keep:
            for entry, news in self.close_finished():
                self.take_off(entry, news)
            self.give_numbers({})

    def take(self, loaded: Loaded, *, keep: bool, save: bool = True) -> None:
        numbers = {e.key: e.number for e in self.entries} if keep else {}
        self.entries = [e for e in loaded.waiting if e.request_id not in self.gone]
        self.moved.clear()
        self.others, self.unreadable = loaded.others, loaded.unreadable
        self.left = [e for e in loaded.entries if e.delegated and e.request_id not in self.gone]
        self.read_at = text.now()
        self.give_numbers(numbers)
        if save:
            self.store.save_copy(self.entries)

    def give_numbers(self, numbers: dict[str, int]) -> None:
        self.entries.sort(key=lambda e: (not turn.of(e).yours, bool(e.later), e.kind == "session"))
        for entry in self.entries:
            entry.number = numbers.get(entry.key, 0) or max(numbers.values(), default=0) + 1
            numbers[entry.key] = entry.number
        self.entries.sort(key=lambda e: e.number)

    def background(self, work: Callable[[], Any], then: Callable[..., None]) -> None:
        """Do `work` beside the page, and `then(result, error)` between two keys."""
        def go() -> None:
            result, error = None, None
            try:
                result = work()
            except BaseException as exc:  # noqa: BLE001 - handed to `then`
                error = exc
            self._inbox.put((then, result, error))
            self.term.wake()

        threading.Thread(target=go, daemon=True).start()

    def read_again(self, *, checks: bool = False) -> None:
        """Read the list beside the page. It never moves an entry or changes a number that the user saw."""
        if self._reading:
            return
        self._reading, self._asked, writes = True, time.monotonic(), self._writes
        if checks:
            self.library.forget()

        def then(loaded: Loaded | None, error: BaseException | None) -> None:
            self._reading = False
            if error is not None:
                self.away = str(error) if isinstance(error, StoreError) else type(error).__name__
                if self.read_at is None:
                    raise error if isinstance(error, StoreError) else StoreError("failed", self.away)
                return
            if writes != self._writes:  # something was recorded meanwhile, so this may be older than that
                self.read_again(checks=checks)
                return
            first, self.fresh, self.away = not self.fresh, True, ""
            self.take(loaded, keep=not first or self.touched)
            self.look_for(self.watched, loaded)
            if self.waiting():
                self.background(self.store.outbox.flush, self.flushed)
            if first or checks:
                self.background(self.close_finished, self.closed_ones)

        self.background(self.store.load, then)

    def keep_up(self) -> None:
        """Read again when it is time, on the list as on an open page."""
        if time.monotonic() - self._asked > AGAIN and self.read_at:
            self.read_again()

    def newer(self, entry: Entry) -> Entry | None:
        """The version that its author has made of this entry since the page was opened, if there is something else to do."""
        now = next((e for e in self.entries if e.key == entry.key), entry)
        if now.request_id == entry.request_id and (now.revision <= entry.revision or same_task(entry, now)):
            return None
        return now

    def look_for(self, entry: Entry | None, loaded: Loaded) -> None:
        """Whether the entry whose page is open left the list, and why. Its author may only be replacing it."""
        if entry and entry.request_id not in self.gone and not any(e.key == entry.key for e in loaded.entries):
            def then(why: str | None, _: BaseException | None) -> None:
                if why:
                    self.over[entry.request_id] = why

            self.background(lambda: self.store.gone(entry), then)

    # What waits for the server

    def waiting(self) -> list[dict[str, Any]]:
        return [row for row in self.kept if not row["trouble"]]

    def flushed(self, rows: list[tuple[dict[str, Any], str, str]] | None, _: BaseException | None) -> None:
        """What became of the acts that had to wait."""
        for row, how, _why in rows or []:
            if how == "sent":
                self._arrived(row)
            elif how == "reopened":
                title = " ".join(text.clean(row["title"]).split())
                self.news.append(f"It had reached its author before you took it back, so it stays: {title}: {row['words']}"
                                 if row["what"] in ("ask", "partly") else f"Opened again: {title}")
        self.read_kept()
        if rows:
            self._writes += 1
            self._asked = 0.0
        self.tell_refused()

    def read_kept(self) -> None:
        """What is kept now. What is not there any more was sent, by this list or by the sweep."""
        before, self.kept = self.waiting(), self.store.outbox.read()
        for row in before:
            if not row["undo"] and not any(r["id"] == row["id"] for r in self.kept):
                self._arrived(row)

    def _arrived(self, row: dict[str, Any]) -> None:
        """An act that had to wait is at the server, so it is now the last one that u opens again."""
        if row["id"] in self._heard or any(act.row.get("id") == row["id"] for act in self.acts):
            return  # told already, or by the act itself
        self._heard.add(row["id"])
        title = " ".join(text.clean(row["title"]).split())
        self.end(row["id"], f"Recorded: {title}: {row['words']}.")
        self.news.append(f"Sent now: {title}: {row['words']}")
        if row["leaves"]:
            self.leave(row["request_id"], row["what"], row["args"])
        entry = next((e for e in self.entries if e.request_id == row["request_id"]), None)
        act = self.held_back.pop(row["id"], None) or entry and Act(
            entry, row["words"], row["what"], row["args"], row["leaves"], 0.0, row=row)
        if act:
            self.sent.append(act)
        else:  # it cannot be opened from here, and u must not pass over it to an older one
            self.sent.clear()

    def leave(self, request_id: str, what: str, args: dict[str, Any]) -> None:
        """The entry is not the user's any more, with an act that the server has. What waits stays under `o`."""
        if what == "later":
            for entry in self.entries:
                if entry.request_id == request_id:
                    entry.later = args["until"]
        else:
            self.entries = [e for e in self.entries if e.request_id != request_id]
        if what in ("later", "delegate"):
            self.moved.add(request_id)
            self._asked = 0.0  # read again, for the rest of what is known about it
        else:
            self.gone.add(request_id)

    def end(self, row_id: str, told: str = "") -> None:
        """What is told of this act when the program ends, in place of what was to be told before."""
        old = self._ends.pop(row_id, "")
        if old in self.farewell:
            self.farewell.remove(old)
        if told:
            self.farewell.append(told)
            self._ends[row_id] = told

    def tell_refused(self) -> None:
        """What the server refused later, perhaps while the list was closed. It is told once."""
        for row in self.kept:
            if not row["trouble"] or row["id"] in self._told or any(row["id"] == a.row.get("id") for a in self.acts):
                continue
            self._told.append(row["id"])
            title = " ".join(text.clean(row["title"]).split())
            told = f"NOT RECORDED: {title}: {row['words']}. " + (
                "It had changed when the server answered again." if row["trouble"] == "changed" else row["trouble"])
            now = next((e for e in self.entries if e.key == row["key"]), None)
            if row["typed"] and now:
                self.unsent.setdefault(now.request_id, row["typed"])
            self.news.append(told + self._words(row["typed"], bool(now)))
            self.end(row["id"], told + (f" Your words were: {row['typed']}" if row["typed"] else ""))

    def closed_ones(self, found: list[tuple[Entry, str]] | None, error: BaseException | None) -> None:
        for entry, news in found or []:
            self.take_off(entry, news)

    def take_off(self, entry: Entry, news: str) -> None:
        self.gone.add(entry.request_id)
        self._writes += 1
        self.entries = [e for e in self.entries if e.request_id != entry.request_id]
        self.news.append(news)

    def close_finished(self) -> list[tuple[Entry, str]]:
        """Entries that wait only for the check of their reviewed action: the same rule as in the sweep.

        Other conditions need the network and are left to the sweep and to opening the entry.
        """
        candidates = [e for e in self.entries if e.action and all("action_check" in c for c in settled.conditions(e))]
        if not candidates:
            return []
        from concurrent.futures import ThreadPoolExecutor
        found, sources = [], settled.Sources(self.library)
        with ThreadPoolExecutor(4) as pool:
            for entry, answer in zip(candidates, pool.map(lambda e: settled.ask(e, sources), candidates)):
                verdict = settled.conclude(entry, answer)
                if verdict.doubt:
                    entry.doubt = {"reason": verdict.doubt, "at": text.stamp(text.now()), "seen": "here"}
                if not verdict.settled or any(a.entry.request_id == entry.request_id for a in self.acts) or any(
                        row["request_id"] == entry.request_id for row in self.kept):
                    continue
                try:
                    self.store.settle(entry, verdict.settled)
                except StoreError:
                    continue
                found.append((entry, f"{entry.title}. Already done: {answer.seen}. {answer.effect}"))
        return found

    def tick(self) -> None:
        """Take in what happened beside the page, and send what was held long enough."""
        while True:
            try:
                then, result, error = self._inbox.get_nowait()
            except queue.Empty:
                break
            then(result, error)
        for act in self.acts:
            if not act.sending and act.due <= time.monotonic():
                self._send(act)

    def wait(self, *, reading: bool = False) -> float | None:
        """Seconds until something has to happen without a key; `reading`: also until the list is read again."""
        ends = [act.due for act in self.acts if not act.sending]
        if reading and not self._reading:
            ends.append(self._asked + AGAIN)
        return max(min(ends) - time.monotonic(), 0.0) if ends else None

    # Acts that can be taken back

    def hold(self, entry: Entry, words: str, what: str, *, leaves: bool = True, typed: str = "", **args: Any) -> str:
        """Keep an act for a moment before the server hears of it. The list comes back with the next entry chosen."""
        if newer := self.newer(entry):  # known to be out of date, so it is not even tried
            if typed:
                self.unsent[newer.request_id] = typed
            raise StoreError("changed", "the entry changed")
        if entry.request_id in self.over:
            self.unsent.update({entry.request_id: typed} if typed else {})
            raise StoreError("changed", "the entry is not on the list any more")
        self.send_now([a for a in self.acts if a.entry.request_id == entry.request_id])
        places = self.visible()
        at = next((i for i, e in enumerate(places) if e.request_id == entry.request_id), 0)
        rest = places[at + 1:] + places[:at]
        self.chosen = rest[0].request_id if rest else "" if leaves else entry.request_id
        self.acts.append(Act(entry, words, what, args, leaves, time.monotonic() + HOLD, typed))
        if typed:
            self.unsent.pop(entry.request_id, None)
        self.message = ""
        return "done"

    def _send(self, act: Act) -> None:
        act.sending = True
        act.row = row = self.store.outbox.row(act.entry, act.what, act.args, act.words, leaves=act.leaves, typed=act.typed)

        def work() -> Entry | None:
            try:
                act.place = self.store.walk(act.entry)
                act.kept = not self.store.outbox.send(row, act.entry)
            except BaseException as exc:  # noqa: BLE001 - told below, or by whoever waits
                act.trouble = exc
                if getattr(exc, "code", "") in OVER:
                    try:
                        act.gone = self.store.gone(act.entry)
                    except StoreError:
                        pass
            finally:
                act.over.set()
            return None if act.trouble or act.kept or act.leaves else self.store.reload(act.entry)

        self.background(work, lambda now, _: self._sent(act, now))

    def _sent(self, act: Act, now: Entry | None = None) -> None:
        if act not in self.acts:
            return
        passed, self.store.outbox.passed = self.store.outbox.passed, []
        if passed:  # they were sent before this one
            self.flushed(passed, None)
        self.read_kept()
        self.acts.remove(act)
        self._writes += 1
        title = " ".join(text.clean(act.entry.title).split())
        if act.kept:
            self.held_back[act.row["id"]] = act
            self.end(act.row["id"], f"Kept here, sent when the server answers: {title}: {act.words}.")
            return
        if act.trouble is None:
            self.sent.append(act)
            self._heard.add(act.row["id"])
            self.end(act.row["id"], f"Recorded: {title}: {act.words}.")
            if act.leaves:
                self.leave(act.entry.request_id, act.what, act.args)
            else:
                self._asked = self._asked if now else 0.0
                now = now or act.entry
                now.number = act.entry.number
                self.entries = [now if e.request_id == now.request_id else e for e in self.entries]
            return
        if isinstance(act.trouble, Unreachable):
            told = ("The server did not answer, and it cannot be kept here either. It may or may not have been recorded: "
                    "look at the entry when the server is back, before you repeat it.")
        elif act.gone:
            told = f"It is not on the list any more. {act.gone}"
        elif getattr(act.trouble, "code", "") in OVER:
            told = "It changed since you read it, so nothing was recorded. Look at it again."
        else:
            told = f"It could not be recorded: {act.trouble or type(act.trouble).__name__}"
        self._not_sent(act, f"NOT RECORDED: {title}: {act.words}. {told}")
        self._asked = 0.0  # so that the list is read again

    def send_now(self, acts: list[Act]) -> None:
        """Send without waiting for the end of the time, and wait for the answer."""
        for act in list(acts):
            if not act.sending:
                self._send(act)
        for act in list(acts):
            self._sent(act) if act.over.wait(60) else self._unknown(act)

    def _unknown(self, act: Act) -> None:
        """The server has not answered in time: it may still record the act, or have done so."""
        if act not in self.acts:
            return
        self.read_kept()
        self.acts.remove(act)
        self._writes += 1
        self._asked = 0.0  # so that the list is read again
        title = " ".join(text.clean(act.entry.title).split())
        if any(row["id"] == act.row.get("id") for row in self.kept):
            self.held_back[act.row["id"]] = act
            self.end(act.row["id"], f"Kept here, sent when the server answers: {title}: {act.words}.")
        else:
            self._not_sent(act, f"NOT KNOWN whether it was recorded: {title}: {act.words}. "
                                "Look at the entry again before you repeat it.")

    def _not_sent(self, act: Act, told: str) -> None:
        """Say it on the list and at the end, and keep what the user typed."""
        self.news.append(told + self._keep(act))
        self.farewell.append(told + (f" Your words were: {act.typed}" if act.typed else ""))

    def _keep(self, act: Act) -> str:
        if not act.typed:
            return ""
        self.unsent[act.entry.request_id] = act.typed
        return self._words(act.typed, not act.gone)

    @staticmethod
    def _words(typed: str, listed: bool) -> str:
        """Where words that did not arrive are now."""
        if not typed:
            return ""
        return (" Your words are kept until you quit: open it, and a offers them again." if listed else
                f" Your words were: {text.clip(' '.join(typed.split()), 300)}")

    def undo(self) -> None:
        act = next((a for a in reversed(self.acts) if not a.sending), None)
        if act is None:
            if self.acts:  # u means this one, and not one before it
                self.message = f"This is being sent: {' '.join(text.clean(self.acts[-1].entry.title).split())}. Press u again in a moment."
            else:
                self.undo_later()
            return
        self.acts.remove(act)
        self.chosen = act.entry.request_id
        self.message = "Taken back. Nothing was recorded, and it is where it was." + self._keep(act)

    def undo_later(self) -> None:
        """Take back what waits for the server, or open again what the server has: the last one first."""
        row = next((r for r in reversed(self.waiting()) if not r["undo"]), None)
        if row:
            if not self.store.outbox.take_back(row["id"]):  # it was sent a moment ago, and this list is about to hear of it
                self.read_kept()
                self.message = f"This was sent just now: {' '.join(text.clean(row['title']).split())}. u opens it again."
                return
            self.read_kept()
            self.end(row["id"])
            act = self.held_back.pop(row["id"], None)
            typed = act.typed if act else row["typed"]
            if typed:
                self.unsent[row["request_id"]] = typed
            self.chosen = row["request_id"]
            stays = row["what"] in ("ask", "partly")
            self.message = (f"Taken back: {' '.join(text.clean(row['title']).split())}. If it did reach the server, "
                            f"it {'stays with its author' if stays else 'is opened again when the server answers'}."
                            + self._words(typed, True))
            return
        act = self.sent[-1] if self.sent else None
        if act is None:
            self.message = "Nothing to take back in this session. o shows what left the list, and can bring it back."
            return
        if act.what in ("ask", "partly"):
            self.message = (f"What you {'asked' if act.what == 'ask' else 'said'} is with its author already. "
                            f"{'a adds' if act.what == 'ask' else 'd says'} something else; o shows what left the list.")
            return
        title = " ".join(text.clean(act.entry.title).split())
        self.paint(Page([bold("TODO")], [f"Opening it again: {title}"], []), Pager())
        try:
            now = self.store.reopen(act.entry, act.what, act.words)
        except Unreachable:
            self.message = "The server does not answer, so it cannot be opened again now. Press u again later."
            return
        except StoreError as exc:
            self.sent.pop()
            self.message = f"It cannot be opened again: {text.clean(exc)}."
            return
        self.sent.pop()
        self.end(act.row["id"], f"Open again: {title}.")
        self.gone.discard(now.request_id)
        if act.what in ("done", "drop") and act.place.get("done"):
            self.store.save_walk(now, act.place)
        self._writes += 1
        if not any(e.key == act.entry.key for e in self.entries):
            self.entries.append(act.entry)  # so that it keeps its number
        try:
            self.refresh(keep=True)
        except Unreachable:
            self._asked = 0.0
        self.chosen = now.request_id
        self.message = f"Open again: {title}. Its author may have acted on it already."

    def drop_acts(self) -> None:
        for act in list(self.acts):
            if act.sending:
                self._sent(act) if act.over.wait(3) else self._unknown(act)
            else:
                self.farewell.append(f"Not recorded, because the list was stopped: {' '.join(text.clean(act.entry.title).split())}"
                                     + (f". Your words were: {act.typed}" if act.typed else ""))
        self.acts = [a for a in self.acts if a.sending]

    # The list

    def run(self) -> int:
        code = 0
        try:
            with self.term.session():
                try:
                    self._loop()
                    if self.acts:
                        self.paint(Page([bold("TODO")], ["Recording what you did..."], []), Pager())
                        self.send_now(self.acts)
                    if self.fresh and (self.gone or self.moved):  # the copy opens the list the next time and answers `status`
                        self.store.save_copy(self.entries, without=self.gone | self.moved)
                except KeyboardInterrupt:
                    self.drop_acts()
                    code = 130
        except Stopped as exc:
            self.drop_acts()
            code = 128 + exc.number
        try:
            self.term.say(*[row for told in self.farewell for row in (
                text.wrap(text.clean(told), self.term.width) if told.startswith(("NOT", "Not")) else [text.clip(told, self.term.width)])])
        except OSError:
            pass
        else:
            if self._told:
                self.store.outbox.drop(*self._told)
        return code or (0 if self.fresh else 3)

    def _loop(self) -> None:
        self.start()
        while True:
            self.tick()
            self.keep_up()
            page = self.list_page()
            self.paint(page, self.pager)
            key = self.term.key(self.wait(reading=True))
            if key == "tick":
                continue
            self.message, self.touched = "", True
            key = PAGE_KEYS.get(key, key)
            if key == "back":
                return
            self.list_key(key)

    def start(self) -> None:
        """The saved copy first, with its age, and the server's answer as soon as it is there."""
        copy = self.store.copied()
        if copy:
            loaded, at = copy
            self.entries, self.left = loaded.waiting, [e for e in loaded.entries if e.delegated]
            self.unreadable, self.read_at = loaded.unreadable, at
            for entry in self.entries:
                if entry.later and text.parse_time(entry.later) <= text.now():
                    entry.later = ""
            self.give_numbers({})
        else:
            self.paint(Page([bold("TODO")], ["Loading the list..."], []), self.pager)
        self.tell_refused()
        self.read_again()

    def visible(self) -> list[Entry]:
        """What can be chosen: first the steps, then what the user sits down for."""
        hidden = self.hidden()
        found = [e for e in self.entries if turn.of(e).yours and e.request_id not in hidden]
        return [e for e in found if e.kind != "session"] + [e for e in found if e.kind == "session"]

    def with_agents(self) -> list[Entry]:
        """Entries that an agent has to move on now."""
        hidden = self.hidden()
        return [e for e in self.entries if turn.of(e).who == turn.AGENTS and e.request_id not in hidden]

    def hidden(self) -> set[str]:
        """Requests that the user is done with, also where the server has not heard of it yet."""
        return (self.gone | {a.entry.request_id for a in self.acts if a.leaves}
                | {row["request_id"] for row in self.waiting() if row["leaves"] and not row["undo"]})

    def on(self) -> Entry | None:
        """The entry under the cursor."""
        shown = self.visible()
        return next((e for e in shown if e.request_id == self.chosen), shown[0] if shown else None)

    def list_key(self, key: str) -> None:
        from . import pages
        shown, on = self.visible(), self.on()
        place = shown.index(on) if on else 0
        moves = {"up": -1, "down": 1, "page up": -max(self.pager.up // 2, 1), "page down": max(self.pager.down // 2, 1)}
        if key in moves:
            to = min(max(place + moves[key], 0), max(len(shown) - 1, 0))
            if to == place:
                self.message = "There is nothing more in that direction."
            elif shown:
                self.chosen = shown[to].request_id
        elif key == "enter" and on:
            self.open(on)
        elif key in ("z", "m") and on:
            self.chosen = on.request_id
            self.show(pages.Later(self, on) if key == "z" else pages.NotMine(self, on))
        elif len(key) == 1 and key.isascii() and key.isdigit():
            number = self.number(key, max((e.number for e in shown), default=0))
            found = next((e for e in shown if e.number == number), None)
            if found:
                self.open(found)
            else:
                self.message = "There is no entry with that number here, so nothing was opened."
        elif key == "/" and self.entries:
            self.find()
        elif key == "o":
            self.show(pages.Others(self))
        elif key == "u":
            self.undo()
        elif key == "?":
            self.show(pages.Help(self, {"Enter", "z", "m", "/", "o", "u", "?", "q"}))
        elif key == "r":
            self.read_again(checks=True)
            self.message = "Reading the list again. It also does that by itself."
        else:
            self.message = {"enter": "There is no entry to open.", "/": "There is no entry to find.",
                            "z": "There is no entry to put off.", "m": "There is no entry to leave.",
                            "l": "What is for later is under o.", "f": "The list shows how long each one takes."
                            }.get(key, pages.nothing(key, "Choose an entry first; Enter opens it."))

    def number(self, typed: str, most: int) -> int:
        """A number of any length: wait for more digits only while one could follow."""
        while 0 < int(typed) * 10 <= most:
            page = self.list_page()
            page.message = f"Open number {typed}: Enter, or another digit"
            self.paint(page, self.pager)
            key = self.term.key(self.wait())
            if key == "tick":
                self.tick()
                continue
            if key == "enter":
                break
            if not (key.isascii() and key.isdigit()):
                return 0
            typed += key
        return int(typed) if 1 <= int(typed) <= most else 0

    def find(self) -> None:
        """Go to the entry that a message names: open it, or choose the next one if several fit."""
        wanted = self.words(self.list_page, "Find a name or words from the title", "find", self.pager, paste=False).casefold()
        if not wanted:
            return
        found = [e for e in self.entries if e.request_id not in self.gone]
        hits = [e for e in found if e.key == wanted] or [
            e for e in found if all(w in f"{e.key} {text.clean(e.title)}".casefold() for w in wanted.split())]
        shown = [e for e in self.visible() if e in hits]
        if not hits:
            self.message = "No open entry has that in its name or title."
        elif len(hits) == 1:
            self.open(hits[0])
        elif not shown:
            self.message = f"{len(hits)} entries fit, but none is your move now: o shows them."
        else:
            places = self.visible()
            at = next((i for i, e in enumerate(places) if e.request_id == self.chosen), -1)
            self.chosen = next((e for e in shown if places.index(e) > at), shown[0]).request_id
            self.message = f"{len(hits)} entries fit; one is chosen. Find again for the next one."

    # Pages

    def open(self, entry: Entry) -> None:
        """The page on which the user acts on it. If its author changes it meanwhile, the new one follows when the user wants it."""
        self.chosen = entry.request_id
        try:
            self._open(entry)
        finally:
            self.watched = None

    def _open(self, entry: Entry) -> None:
        from . import pages, walk
        told = ""
        before: dict[str, Any] | None = None
        while True:
            self.watched = entry
            view = pages.view_for(self, entry)
            view.message = told
            if before and isinstance(view, walk.Steps):
                view.inherit(before)
            result, before = self.show(view), None
            if result == "changed":  # the user asked for it
                old, entry = entry, next((e for e in self.entries if e.key == entry.key), entry)
                told, before = "This is the new version.", view.state if isinstance(view, walk.Steps) else None
                if (words := self.unsent.pop(old.request_id, "")):
                    self.unsent.setdefault(entry.request_id, words)
            elif result == "turn":  # from the steps to the decision, or back
                told = ""
            else:
                return

    def show(self, view: View) -> str:
        """Show a page and give it the keys, until it says how it ended."""
        view.touch()
        while True:
            self.tick()
            self.keep_up()
            if (ended := view.look()) is not None:
                return ended
            if not view.since and view.careful:  # what was typed before the page was there was not meant for it
                self.term.forget_typed()
            self.paint(view.page(), view.pager)
            view.since = view.since or time.monotonic()
            key = self.term.key(self.wait(reading=True))
            if key == "tick":
                if self.term.size != self.term.drawn_size:
                    view.touch()
                continue
            view.message = ""
            if self.term.size != self.term.drawn_size:
                view.touch()
                view.message = "The window changed its size. Read the page again, then press the key again."
                continue
            key = PAGE_KEYS.get(key, key)
            moves = {"up": -1, "down": 1, "page up": -view.pager.up, "page down": view.pager.down}
            if key in moves:
                before = view.pager.top
                view.pager.top += moves[key]
                self.paint(view.page(), view.pager)
                if view.pager.top == before:
                    view.message = "There is nothing more in that direction."
                continue
            if view.by_accident(key):
                view.message = f"That was quick: read this page, wait a moment, then press {'Enter' if key == 'enter' else key} again."
                continue
            try:
                result = view.press(key)
            except Unreachable:
                view.message = "The server did not answer, so nothing was run, copied or recorded. Try again later."
                self.away = self.away or "no answer"
                continue
            except StoreError as exc:
                if exc.code in OVER:
                    view.message = CHANGED
                    self.read_again()
                else:
                    view.message = f"It could not be recorded: {text.clean(exc)}"
                continue
            if result is not None:
                return result

    def meant(self, since: float, pause: float = 60.0) -> bool:
        """Whether the last key was pressed for what is on the screen: not held down, typed ahead or part of a paste."""
        pause = min(pause, SOON)
        return not pause or self.term.pause >= pause and time.monotonic() - since >= pause and not self.term.more(HELD)

    def words(self, page: Callable[[], Page], label: str, verb: str, pager: Pager, *, most: int = 0, start: str = "",
              paste: bool = True, check: Callable[[str], str] | None = None, message: str = "") -> str:
        """Let the user type under a page. "" goes back. `check` says what is wrong with it, if anything."""
        typed, last, since = Field(label, start, paste=paste), "", 0.0
        while True:
            self.tick()
            self.keep_up()
            under = page()
            under.field, under.message = typed, message
            under.keys = [("Enter", verb), ("Esc", "back")]
            self.paint(under, pager)
            since = since or time.monotonic()
            try:
                key = self.term.key(self.wait(reading=True))
            except KeyboardInterrupt:  # here it only ends the typing
                return ""
            if key == "tick":
                continue
            message = ""
            if key in ("page up", "page down"):
                pager.top += -pager.up if key == "page up" else pager.down
                continue
            ended, before, last = typed.press(key, self.term), last, key
            value = typed.value.strip()
            # Enter comes soon after typing, but not after a paste, another Enter or on words that were there already.
            if ended == "done" and value and not self.meant(since, 0.02 if len(before) == 1 else 60.0):
                message = "That was quick: read it, wait a moment, then press Enter again."
                continue
            if ended == "back" or ended and value in ("q", "Q"):
                return ""
            if not ended:
                continue
            if not value:
                message = "Nothing is typed yet. Esc goes back."
            elif most and len(value) > most:
                message = f"It is {len(value) - most} characters too long, of at most {most}. Shorten it."
            elif not check or not (message := check(value)):
                return value

    def paint(self, page: Page, pager: Pager) -> None:
        """Head and keys always stay; only the text between them moves."""
        term, width = self.term, self.term.width
        size = term.size
        keys = key_rows(page.keys, min(width, size.columns))
        message = [bold(row) for row in text.wrap(page.message, min(width, size.columns))] if page.message else []
        body = pieces(page.body, size.columns, term.simple)
        typed, cursor = [], None
        if page.field:
            typed, row, column = page.field.rows(min(width, size.columns), max((size.lines - len(keys) - 4) // 2, 2))
        head = pieces(page.head, size.columns, term.simple)
        spare = size.lines - len(keys) - len(message) - len(typed) - 1
        if spare - len(head) < 1:  # a window of a few rows
            head = head[:max(spare - 1, 0)]
        room = max(spare - len(head), 1)
        if page.show >= 0:
            at = len(pieces(page.body[:page.show], size.columns, term.simple))
            pager.top = min(max(pager.top, at - room + 3), at)
        pager.top = min(max(pager.top, 0), max(len(body) - room, 0))
        shown = body[pager.top:pager.top + room]
        pager.up = pager.down = max(room - 1, 1)
        pager.rows = [mark(row, n, size.columns) for n, row in enumerate(body)]
        pager.seen.update(pager.rows[pager.top:pager.top + room])
        cut = len(shown) < len(body)
        gap = dim(text.clip(f"rows {pager.top + 1}-{pager.top + len(shown)} of {len(body)}; space turns the page", size.columns)) if cut else ""
        fill = [] if term.simple else [""] * (room - len(shown))
        rows = [*head, *shown, *fill, gap, *typed, *message, *keys]
        if page.field:
            cursor = (len(rows) - len(keys) - len(message) - len(typed) + row, column)
        term.draw(rows, cursor)

    def list_page(self) -> Page:
        width, shown, on = self.term.width, self.visible(), self.on()
        head, rows, at = list_rows(self, shown, on, width)
        keys = [("Enter", "open"), ("z", "not now"), ("m", "not mine"), ("/", "find")] if shown else []
        held = [a for a in self.acts if not a.sending]
        message = self.message
        if held and not message:
            title = " ".join(text.clean(held[-1].entry.title).split())
            back = f", sent in {HOLD:.0f} s; u takes it back"
            words = f": {held[-1].words}"
            message = text.clip(title, max(width - len(back) - text.cells(words), 12)) + words + back
        return Page(head, rows, [*keys, ("o", "with agents"), ("?", "keys"), ("q", "quit")], message, show=at)

    # For the pages

    def folder(self, entry: Entry) -> tuple[Path | None, str]:
        """Where the entry's commands belong, or why they cannot run here."""
        here, host, directory = socket.gethostname(), entry.where["host"], entry.where["directory"]
        if host not in ("-", "localhost") and host.split(".")[0].casefold() != here.split(".")[0].casefold():
            return None, f"It cannot run here: it belongs on another machine, and this one is {text.clean(here)}."
        try:
            folder = Path.home() if directory == "-" else Path(directory).expanduser()
        except RuntimeError:  # ~name of a user who does not exist
            folder = Path(directory)
        if not folder.is_absolute() or not folder.is_dir():
            return None, "It cannot run here: its directory does not exist on this machine."
        return folder, ""

    def execute(self, command: str, folder: Path, name: str) -> tuple[int, str]:
        """Run what was shown, on the normal screen, where its output stays. Nothing is sent while it runs, so before."""
        self.send_now(self.acts)
        term, line = self.term, dim("-" * min(self.term.width, 60))
        with term.outside():
            term.say("", *command_rows(command, term.width, f"{name} runs now"), line)
            code, output = shell.run(command, folder)
            term.say(line, bold(f"{name} ended: " + (f"exit status {code}." if code >= 0 else f"stopped by signal {-code}.")))
        return code, output

    def check(self, ready: Ready, part: str = "check") -> Outcome:
        return actions.check(ready, part)

    def settle(self, ready: Ready) -> Outcome:
        """Some effects need a moment; look again until the reviewed limit."""
        end = time.monotonic() + ready.action.settle_seconds
        outcome = self.check(ready)
        while outcome.state != "done" and time.monotonic() < end:
            time.sleep(min(3, max(end - time.monotonic(), 0)))
            outcome = self.check(ready)
        return outcome

    def start_action(self, ready: Ready) -> tuple[int, str]:
        """Run it on the normal screen: the exit status, and why it did not start. What is held is sent before."""
        self.send_now(self.acts)
        with self.term.outside():
            try:
                return actions.run(ready), ""
            except ActionError as exc:
                return -1, str(exc)

    def judge(self, entry: Entry) -> settled.Verdict:
        """Whether it is still needed, as far as a program can see."""
        if not (entry.done_when and "cannot_check" not in entry.done_when[0] or entry.action):
            return settled.Verdict()
        return settled.judge(entry, settled.Sources(self.library, 5))

    def old_copy(self) -> str:
        return f"The server does not answer; this was read {text.ago(self.read_at)}."

    def current(self, entry: Entry) -> None:
        """Read it again before anything runs, and stop if it is no longer what is on the screen."""
        self.send_now([a for a in self.acts if a.entry.request_id == entry.request_id])
        if self.away and time.monotonic() - self._asked < AGAIN:  # known a moment ago, so it is not waited for again
            raise Unreachable("no-answer", "the server does not answer")
        now = self.store.reload(entry)
        if now.state != "open" or now.delegated or not same_task(entry, now) or now.started and not entry.started:
            raise StoreError("changed", "the entry changed")
        adopt(entry, now)


def adopt(entry: Entry, now: Entry) -> None:
    """Take over what the server knows better, and keep the place of the user."""
    vars(entry).update({k: v for k, v in vars(now).items() if k not in ("number", "at_step", "begun")})


def pieces(rows: list[str], columns: int, simple: bool = False) -> list[str]:
    """Rows of the window: a long command takes several."""
    out: list[str] = []
    for row in rows:
        if simple or not isinstance(row, Command):
            style = {"1": bold, "2": dim}.get(getattr(row, "code", ""), str)
            fits = simple or text.cells(row) <= columns
            out += [row] if fits else [style(part) for part in text.wrap(row, columns)]
            continue
        for part in range(max(-(-len(row) // columns), 1)):
            piece = Piece(row[part * columns:(part + 1) * columns])
            piece.whole, piece.part = row, part
            out.append(piece)
    return out


def mark(row: str, number: int, columns: int) -> tuple:
    if isinstance(row, Piece):
        return ("command", str(row.whole), row.part, columns)
    return ("command", str(row), 0, columns) if isinstance(row, Command) else ("row", str(row), number)


# Drawing

def led(lead: str, value: object, width: int, under: int = 0) -> list[str]:
    """Foreign text after a word of the tool; what does not fit goes on in rows with the mark."""
    under = under or min(len(lead), 14)
    words = " ".join(text.clean(value).split())
    if text.cells(lead + words) <= width:
        return [lead + words]
    first, *_ = text.wrap(words, width - text.cells(lead))
    rest = words[len(first):].strip()
    return [lead + first, *(" " * under + "| " + row for row in (text.wrap(rest, width - under - 2) if rest else []))]


def labelled(label: str, value: object, width: int, *, whole: bool = True) -> list[str]:
    """A name beside a text of someone else; above it in a narrow window."""
    if width < 56:
        return [label, *(foreign_rows(value, width) if whole else quote(value, width))]
    rows = quote(value, width - 16)
    return [f"{label if n == 0 else '':<15} {row}" for n, row in enumerate(rows)] + (
        copyable(value, rows, width) if whole else [])


def titled(entry: Entry, right: str, width: int) -> list[str]:
    """The first row of every page of an entry."""
    title = " ".join(text.clean(entry.title).split())
    gap = width - text.cells(title) - text.cells(right)
    if gap >= 2:
        return [bold(title + " " * gap + right)]
    return [*map(bold, quote(entry.title, width)), dim(right)] if right else [*map(bold, quote(entry.title, width))]


def list_rows(app: App, shown: list[Entry], on: Entry | None, width: int) -> tuple[list[str], list[str], int]:
    """Head and body of the list, and which row the cursor is on."""
    steps, sits = [e for e in shown if e.kind != "session"], [e for e in shown if e.kind == "session"]
    head = f"TODO   {len(steps)} for you, about {text.effort(sum(e.minutes for e in steps))}" if steps else "TODO   Nothing for you"
    head += f"   {len(sits)} to sit down for" if sits else ""
    read = f"{app.read_at.astimezone():%H:%M:%S}" if app.read_at else ""
    if app.away:
        state = f"NOT REACHED, read {text.ago(app.read_at)}" if app.read_at else "NOT REACHED"
    else:
        state = f"read {read}" if app.fresh else f"copy from {text.ago(app.read_at)}, loading..." if app.read_at else "loading..."
    gap = width - text.cells(head) - text.cells(state)
    top = [bold(head + " " * gap + state)] if gap >= 3 else [bold(text.clip(head, width)), dim(state)]
    rows: list[str] = []
    at, digits = -1, len(str(max((e.number for e in shown), default=1)))
    marks = {row["request_id"]: f"{row['words']}, not sent yet" for row in app.waiting() if not row["leaves"] and not row["undo"]}
    marks |= {a.entry.request_id: a.words for a in app.acts if not a.leaves}

    def told(entry: Entry) -> None:
        nonlocal at
        chosen = entry is on
        facts = "  ".join(filter(None, [marks.get(entry.request_id) or badge(entry), due(entry),
                                        KIND_WORDS[entry.kind] if width >= 70 else "", text.effort(entry.minutes)]))
        lead = f"{'>' if chosen else ' '} {entry.number:>{digits}}  "
        title = " ".join(text.clean(entry.title).split())
        style = bold if chosen else str
        space = width - len(lead) - text.cells(title) - text.cells(facts)
        if chosen:
            at = len(rows)
        if space >= 2:
            rows.append(style(lead + title + " " * space + facts))
        elif chosen:  # told whole, with the facts below
            rows.extend(map(bold, led(lead, entry.title, width, 5)))
            rows.append("     " + text.clip(facts, width - 5))
        else:
            title = text.clip(title, max(width - len(lead) - text.cells(facts) - 2, 12))
            rows.append(text.clip(lead + title + " " * max(width - len(lead) - text.cells(title) - text.cells(facts), 2) + facts, width))
        if chosen:
            new = "New answer. " if entry.questions and not entry.open_question else ""
            rows.extend(map(dim, led(f"     {new}Frees: ", reach(entry), width, 5)))

    for entry in steps:
        told(entry)
    if sits:
        rows += [""] if rows else []
        rows.append("Sit down for")
        for entry in sits:
            told(entry)
    if not shown:
        rows.append("Nothing for you.")
    tail = []
    kept = sum(not row["undo"] for row in app.waiting())
    if kept:
        tail += text.wrap(f"{kept} kept here, sent when the server answers. o shows {'it' if kept == 1 else 'them'}.", width)
    away = app.with_agents()
    asked = sum(bool(e.open_question) for e in away)
    agents = [f"{asked} question{'' if asked == 1 else 's'}"] if asked else []
    agents += [f"{len(away) - asked} to be confirmed"] if len(away) > asked else []
    agents += [f"{len(app.left)} left to {'its author' if len(app.left) == 1 else 'their authors'}"] if app.left else []
    agents += [f"{len(app.others)} from other tools"] if app.others else []
    if agents:
        tail += map(dim, text.wrap(f"With agents: {', '.join(agents)}. o shows them.", width))
    hidden = app.hidden()
    later = sorted(e.later for e in app.entries if e.later and e.request_id not in hidden)
    if later:
        tail += map(dim, text.wrap(f"Later: {len(later)}, {'the first ' if len(later) > 1 else ''}back on {text.day(text.parse_time(later[0]))}. o shows them.", width))
    tail += unreadable_rows(app.unreadable[:2], len(app.unreadable), width)
    for news in app.news[-3:]:
        tail += led("" if news.startswith(("NOT", "Sent now", "Opened again")) else "Taken off: ", news, width, 2)
    return top + [""], rows + ([""] + tail if tail else []), max(at, 0)


def due(entry: Entry) -> str:
    """A deadline that is near, as a word."""
    if not entry.by:
        return ""
    days = (datetime.fromisoformat(entry.by).date() - datetime.now().date()).days
    return "overdue" if days < 0 else "by today" if days == 0 else "by tomorrow" if days == 1 else (
        f"by {text.day(text.parse_time(entry.by + 'T12:00:00Z'))}" if days <= 7 else "")


def asked_words(entry: Entry) -> str:
    """Who has the open question, or why it waits. "" without one."""
    now = question.status(entry) if entry.open_question else None
    return now.words if now else ""


def unanswered(entry: Entry) -> str:
    """The same as a sentence of the page."""
    words = asked_words(entry)
    return f"{words[0].upper()}{words[1:]}." if words.startswith("no answer") else f"No answer yet: {words}."


def reach(entry: Entry) -> str:
    return f"{entry.waiting} ({len(entry.items)} tasks)" if len(entry.items) > 1 else entry.waiting


def running(entry: Entry) -> str:
    if entry.kind == "session":
        return f"you started it {text.ago(text.parse_time(entry.started))}"
    return f"started {text.ago(text.parse_time(entry.started))}, may still be running"


FAILED_STEP = re.compile(r"Step (\d{1,2}) of \d{1,2} failed")
STATUS = re.compile(r"exit status (\d{1,3})")


def badge(entry: Entry) -> str:
    if entry.started:
        return "you started it" if entry.kind == "session" else "started, no result yet"
    if entry.open_question:
        step = FAILED_STEP.match(entry.open_question["question"])
        if step:
            return text.clip(f"stopped at step {step[1]}, {asked_words(entry)}", 60)
        return text.clip(f"you asked: {asked_words(entry)}", 60)
    if entry.failed:
        return "last try failed"
    if entry.left:
        return "partly done"
    if entry.blanks:
        return "incomplete"
    if entry.doubt:
        if turn.of(entry).words == "not confirmed":
            return "not confirmed"
        return "probably not needed" if entry.doubt["reason"].startswith("Probably") else "may be out of date"
    if entry.at_step:
        at = min(entry.at_step + 1, len(entry.steps))
        return ("answered, " if entry.questions else "") + f"step {at} of {len(entry.steps)}"
    if entry.questions:
        return "answered"
    if entry.stale:
        return "may be out of date"
    return ""


_PERSON = re.compile(r"(?i)\b(?:yubikey|(?:security|hardware|private) key|passwords?|passphrases?|2fa|(?:one-time|verification) code"
                     r"|fingerprint|sign(?:s|ed|ing|ature)?|sign-?in|log ?-?in|sudo)\b|\bPIN\b")
_NO_WAY_BACK = re.compile(r"(?i)\W*(?:(?:there is )?no(?:ne|t possible)?\b(?! need)|(?:it |this )?(?:can\s?not|can't)\b|irreversible|gone\b)")


def needs_person(entry: Entry, ready: Ready | None = None) -> bool:
    """Whether only the user can do this step. Where that is not clear, yes: then nothing is handed over."""
    if entry.kind == "decide":
        return False
    if entry.kind in ("sign", "sign-in") or entry.action and (ready is None or ready.action.needs_key):
        return True
    if entry.kind == "session" and _PERSON.search(entry.ready):
        return True
    steps = (part for step in entry.steps for part in (step["say"], step.get("run", "")))
    return any(_PERSON.search(part) for part in (entry.title, entry.why, entry.expected, *steps))


def left_rows(entry: Entry, person: bool, width: int) -> list[str]:
    """What leaving it to the author means, before the user agrees."""
    if person:
        return [*text.wrap("Its author has to find a way without you, or explain why it needs you. Until then it is not done.",
                           width), *text.wrap("This approves nothing.", width)]
    rows = []
    if entry.kind == "decide":
        best = next(o for o in entry.options if o.get("recommended"))  # every decision has exactly one
        rows = ["Its author recommends:", *foreign_rows(f"{best['label']}: {best['outcome']}", width)]
    else:
        rows = text.wrap("Its author chooses whether and how to do it.", width)
    rows += [bold(row) for row in text.wrap(LIMIT, width)]
    if _NO_WAY_BACK.match(text.clean(entry.way_back)):
        rows += [bold("There is no way back: what it changes is gone for good. Its author says:")]
    else:
        rows += ["The way back"]
    return rows + foreign_rows(entry.way_back, width)


def list_lines(found: list[Entry], width: int) -> list[str]:
    """The list as plain text: everything about every entry, by name and not by number."""
    ready = [e for e in found if turn.of(e).yours]
    head = "Nothing waits for you." if not ready else (
        "1 thing waits for you" if len(ready) == 1 else f"{len(ready)} things wait for you")
    if ready:
        head += f", about {text.effort(sum(e.minutes for e in ready))} in all"
    if len(found) > len(ready):
        later = sum(bool(e.later) for e in found)
        away = len(found) - len(ready) - later
        head += f" ({', '.join(filter(None, [f'{away} with agents' if away else '', f'{later} for later' if later else '']))})"
    lines: list[str] = [*map(bold, text.wrap(head, width)), ""]
    for entry in ready:
        title, mark = " ".join(text.clean(entry.title).split()), badge(entry)
        facts = "  ".join(filter(None, [mark, due(entry), KIND_WORDS[entry.kind], text.effort(entry.minutes)]))
        gap = width - 2 - text.cells(title) - text.cells(facts)
        lines += [f"| {title}{' ' * gap}{facts}"] if gap >= 2 else [*quote(title, width), text.clip(f"|   {facts}", width)]
        since = f", {text.ago(entry.created)}" if entry.created else ""
        lines += [dim("|   " + row) for part in (f"Frees: {text.clean(reach(entry))}", f"Name: {entry.key}{since}")
                  for row in text.wrap(part, width - 4)]
        lines.append("")
    return lines


def settled_lines(found: list[tuple[Entry, str]], width: int, first: int = 1) -> list[str]:
    if not found:
        return ["Nothing left the list without you in the last 7 days."]
    lines = [bold("Left the list without you in the last 7 days"), ""]
    for number, (entry, note) in enumerate(found, first):
        lines += [*quote(f"{number}. {entry.title}", width), *map(dim, quote(f"   Name: {entry.key}. {note}", width)), ""]
    return lines[:-1]


def unreadable_rows(some: list[dict[str, Any]], count: int, width: int) -> list[str]:
    if not count:
        return []
    rows = ["1 entry cannot be read. Its author has to repair it:" if count == 1
            else f"{count} entries cannot be read. Their authors have to repair them:"]
    return rows + [outside_words(snapshot, width) for snapshot in some]


def command_rows(command: str, width: int, name: str) -> list[str]:
    """A command as one unbroken line. One that could mislead the eye is framed instead, and cannot be copied."""
    odd = text.odd_characters(command)
    if odd:
        return [f"{name}:", *("|   " + row for row in text.fold(text.visible(command), width - 4)),
                *text.wrap(f"CAREFUL, unusual in a command: {', '.join(odd[:8])}", width)]
    return [f"{name}:", Command(command), *([dim("(it ends here)")] if len(command) > width else [])]


def foreign_rows(value: object, width: int, *parts: object) -> list[str]:
    """Foreign text, and then whole what the rows cut in two although someone may want to copy it.

    `parts` are the pieces that an agent wrote, if the text has other words around them.
    """
    rows = quote(value, width)
    return rows + [row for part in parts or (value,) for row in copyable(part, rows, width)]


def copyable(part: object, rows: list[str], width: int) -> list[str]:
    return [row for cut in text.whole(part, rows)
            for row in command_rows(cut, width, "From this text in one piece, NOT REVIEWED")]


def option_rows(entry: Entry, width: int) -> list[str]:
    rows = ["Your options"]
    for number, option in enumerate(entry.options, 1):
        rows += quote(f"{number}. {option['label']}" + (" (recommended)" if option.get("recommended") else ""), width)
        outcome = ["|    " + row for row in text.wrap(text.clean(option["outcome"], multiline=True), width - 5)]
        rows += outcome
        for part in text.whole(option["outcome"], outcome):
            rows += command_rows(part, width, "From this text in one piece, NOT REVIEWED")
    return rows


def entry_head(entry: Entry, width: int) -> list[str]:
    facts = (f"{KIND_WORDS[entry.kind]}, {text.effort(entry.minutes)}"
             + (f", since {text.ago(entry.created)}" if entry.created else "")
             + (f", needed by {text.day(text.parse_time(entry.by + 'T12:00:00Z'))}" if entry.by else ""))
    rows: list[str] = [*map(bold, quote(entry.title, width)), *map(dim, text.wrap(facts, width))]
    if entry.steps or entry.open:
        rows += map(bold, text.wrap(UNREVIEWED if entry.steps else UNREVIEWED_ONE, width))
    if entry.started:
        rows += map(bold, text.wrap(running(entry).capitalize() + ".", width))
    return [*rows, ""]


def entry_lines(entry: Entry, width: int, *, ready: Ready | None = None, problem: str = "") -> list[str]:
    lines: list[str] = []

    def part(name: str, *values: str) -> None:
        lines.append(name)
        for value in values:
            lines.extend(foreign_rows(value, width))
        lines.append("")

    if ready:
        part(f"Reviewed action of {ready.repo}" + ("" if ready.action.run else "; you do it by hand, the check is automatic"),
             ready.what())
    elif entry.action:
        given = ", ".join(f"{k}={v}" for k, v in sorted(entry.action["params"].items()))
        part("Its reviewed action", f"{entry.action['id']} of {entry.action['repo']}" + (f" ({given})" if given else ""))
        if problem:
            part("It cannot run now", problem)
    if entry.blanks:
        lines += [*text.wrap(f"Incomplete: its author left this blank: {', '.join(entry.blanks)}", width), ""]
    if entry.doubt:
        part("Look again before you start", entry.doubt["reason"])
    if entry.again:
        part("Back on the list because", entry.again)
    if entry.left:
        part(f"You did a part of it ({text.ago(text.parse_time(entry.left['at']))})",
             entry.left["note"].removeprefix(PARTLY))
    part("Why it needs you" if entry.kind == "session" else "Why", entry.why)
    part("What waits for it", reach(entry))
    for asked in entry.questions[-3:]:
        reply = next((a for a in entry.answers if a["to"] == asked["revision"]), None)
        part(f"You asked ({text.ago(text.parse_time(asked['at']))})", asked["question"])
        if reply:
            part("Answer", reply["answer"])
        else:
            lines[-1:] = [*text.wrap(unanswered(entry), width), ""]
    if entry.failed:
        part(f"The last try failed ({text.ago(text.parse_time(entry.failed['at']))})", entry.failed["note"])
    if entry.kind == "decide":
        lines += [*option_rows(entry, width), ""]
    where = entry.where["host"] + (f", in {entry.where['directory']}" if entry.where["directory"] != "-" else "")
    if entry.steps:
        lines += ["Steps for you to do, on", *foreign_rows(where, width, entry.where["directory"])]
        count = 0
        for number, step in enumerate(entry.steps, 1):
            lines += foreign_rows(f"{number}. {step['say']}", width, step["say"])
            if step.get("run"):
                count += 1
                lines += command_rows(step["run"], width, f"Command {count}, NOT REVIEWED")
        lines.append("")
    if entry.kind == "session":
        part("Have ready", entry.ready)
        part("A good end", entry.expected)
        if entry.open:
            lines += [*command_rows(entry.open, width, "Enter opens it with this command, NOT REVIEWED"),
                      "on", *foreign_rows(where, width, entry.where["directory"]), ""]
    else:
        part("When it worked", entry.expected)
    if entry.way_back != NO_WAY_BACK:
        part("Way back", entry.way_back)
    if entry.done_when and "cannot_check" not in entry.done_when[0]:
        part("Settled when", "; ".join(map(settled.describe, entry.done_when)))
    lines += author_rows(entry, width)
    checked = text.parse_time(entry.precondition["checked_at"])
    if entry.precondition["check"] != NOT_CHECKED:
        lines.append(f"Checked by its author {text.ago(checked)}" + (", may be out of date" if entry.stale else ""))
        lines += foreign_rows(f"{entry.precondition['check']}: {entry.precondition['result']}", width,
                              entry.precondition["check"], entry.precondition["result"])
    if entry.no_routine:
        lines += foreign_rows(f"No routine does it: {entry.no_routine}", width, entry.no_routine)
    if entry.check:
        lines += command_rows(entry.check, width, "To check afterwards, NOT REVIEWED")
    return lines


def author_rows(entry: Entry, width: int) -> list[str]:
    """Which session put it here and last changed it. Nothing proves it: it is what they said about themselves."""
    def told(row: dict[str, str]) -> str:
        return f"{row['agent']}, session {row['session']}, {text.ago(text.parse_time(row['at']))}"

    rows = [f"{word} {told(entry.author[part])}" for part, word in (("added", "Added by"), ("changed", "Last changed by"))
            if part in entry.author]
    if "added" not in entry.author and entry.links:
        rows.insert(0, "Added by session " + ", ".join(sorted({d["session_id"] for d in entry.links})[:3]))
    return ["Who put it here, in their own words", *(row for value in rows for row in quote(value, width)), ""] if rows else []


def outside_words(snapshot: dict[str, Any], width: int) -> str:
    """One row for a request that this list cannot read; nothing about it is certain."""
    packet = snapshot.get("packet")
    title = packet.get("required_outcome") if isinstance(packet, dict) else None
    try:
        since = text.ago(text.parse_time(snapshot.get("created_at")))
    except (ValueError, OverflowError):
        since = ""
    title = " ".join(text.clean(title if isinstance(title, str) else "(no title)").split())
    return f"| {text.clip(title, width - 4 - len(since))}  {since}".rstrip()
