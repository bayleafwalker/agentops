"""The list and one entry on a real terminal: act, skip, ask, or say it is done.

Every row that holds text from a request, a repository or a program starts with `| `.
The tool's own rows never do, and the terminal does not wrap rows by itself. The one
exception is a command, path or link to copy: it is one unbroken line in plain ASCII
that the terminal may wrap, always after a row of the tool that announces it and, when
it is longer than a row, before one that ends it.
"""
from __future__ import annotations

import base64
import codecs
import os
import re
import select
import socket
import subprocess
import sys
import termios
import time
import tty
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from typing import Any

from . import actions, origin, question, settled, shell, text
from .actions import ActionError, Library, Outcome, Ready
from .entry import NO_WAY_BACK, NOT_CHECKED, PARTLY, QUICK, Entry
from .store import LIMIT, QUESTION as NOTE, Store, StoreError, Unreachable
from .text import quote

KIND_WORDS = {"hands": "by hand", "sign": "sign", "decide": "decide", "sign-in": "sign in", "look": "look",
              "session": "sit down"}
_KEYS = {b"\x1b[A": "up", b"\x1b[B": "down", b"\x1bOA": "up", b"\x1bOB": "down", b"\x1b[D": "back",
         b"\x1b[5~": "page up", b"\x1b[6~": "page down", b" ": "page down", b"b": "page up",
         b"\x1b": "back", b"\x7f": "back", b"\r": "enter", b"\n": "enter", b"k": "up", b"j": "down"}
UNREVIEWED = "NOT REVIEWED: an agent wrote these steps. Read each command before you use it."
UNREVIEWED_ONE = "NOT REVIEWED: an agent wrote the command. Read it before you use it."


def agent_session() -> str:
    """Name what says that an agent started this process, if anything does."""
    return origin.agent_sign()


def is_terminal() -> bool:
    try:
        return sys.stdin.isatty() and sys.stdout.isatty() and os.tcgetpgrp(0) == os.getpgrp()
    except OSError:
        return False


class Styled(str):
    """A whole row in bold (1) or dim (2)."""
    code = ""


def bold(value: str) -> Styled:
    row = Styled(value)
    row.code = "1"
    return row


def dim(value: str) -> Styled:
    row = Styled(value)
    row.code = "2"
    return row


class Command(Styled):
    """One unbroken line, exactly as written, so that a mouse selection copies it whole."""
    code = "36"


class Terminal:
    """Whole-screen redraws and single keys; plain rows when the terminal is simple."""

    def __init__(self) -> None:
        self.simple = os.environ.get("TERM", "dumb") in ("", "dumb")
        self.colour = not self.simple and "NO_COLOR" not in os.environ
        self.ahead = b""  # typed after the end of a line that was read together with it

    @property
    def width(self) -> int:
        return max(min(self.columns, 100), 30)

    @property
    def columns(self) -> int:
        return self.size.columns

    @property
    def size(self) -> os.terminal_size:
        """The window as it is now, however small. COLUMNS and LINES may be old, so they do not count."""
        try:
            size = os.get_terminal_size(sys.stdout.fileno())
        except (OSError, ValueError):
            size = os.terminal_size((0, 0))
        return os.terminal_size((size.columns or 80, size.lines or 24))

    def rows(self, row: str) -> int:
        """How many rows of the screen it takes."""
        if isinstance(row, Command):
            return max(-(-len(row) // self.columns), 1)
        return 1 if row.startswith("| ") else max(len(text.wrap(row, self.width)), 1)

    @property
    def height(self) -> int:
        return self.size.lines

    def clear(self) -> None:
        sys.stdout.write("\n" if self.simple else "\x1b[H\x1b[2J")
        sys.stdout.flush()

    def say(self, *rows: str) -> None:
        # Without automatic wrapping no text can reach a row that this tool did not start.
        sys.stdout.write("" if self.simple else "\x1b[?7l")
        for row in rows:
            code = getattr(row, "code", "")
            if isinstance(row, Command):
                row = f"\x1b[{code}m{row}\x1b[0m" if self.colour else str(row)
                sys.stdout.write(row + "\n" if self.simple else f"\x1b[?7h{row}\n\x1b[?7l")
                continue
            foreign = row.startswith("| ")
            for part in ([row] if foreign or text.cells(row) <= self.width else text.wrap(row, self.width)):
                sys.stdout.write((f"\x1b[{code}m{part}\x1b[0m" if code and self.colour else part) + "\n")
        sys.stdout.write("" if self.simple else "\x1b[?7h")
        sys.stdout.flush()

    def quote(self, value: object) -> None:
        self.say(*foreign_rows(value, self.width))

    def copy(self, value: str) -> str:
        """Put text on the clipboard and say honestly how sure that is."""
        def give(*argv: str) -> bool:
            try:
                return subprocess.run(argv, input=value.encode(), stdout=subprocess.DEVNULL, timeout=3,
                                      stderr=subprocess.DEVNULL, check=False).returncode == 0
            except (OSError, subprocess.TimeoutExpired):
                return False

        far = any(os.environ.get(name) for name in ("SSH_CONNECTION", "SSH_TTY"))
        # Over ssh a Wayland clipboard would be the other machine's; a forwarded X display is this one's.
        if os.environ.get("WAYLAND_DISPLAY") and not far and give("wl-copy"):
            return "Copied to the clipboard."
        if os.environ.get("DISPLAY") and give("xclip", "-selection", "clipboard"):
            return "Copied to the clipboard."
        if os.environ.get("TMUX") and give("tmux", "load-buffer", "-w", "-"):
            return ("Copied to the tmux buffer: paste with your tmux prefix and ]. "
                    "It is also on the clipboard if your terminal allows that.")
        if self.simple:
            return "Not copied: no clipboard can be reached from here. Select it with the mouse."
        sys.stdout.write(f"\x1b]52;c;{base64.b64encode(value.encode()).decode()}\x07")
        sys.stdout.flush()
        return ("Copied, if your terminal allows it; it gives no answer. "
                "If pasting brings something else, select the command with the mouse.")

    @contextmanager
    def echo(self, on: bool) -> Iterator[None]:
        """Keys pressed while the tool draws must not appear on the page; what a command asks for must."""
        fd = sys.stdin.fileno()
        before = termios.tcgetattr(fd)
        ours = termios.tcgetattr(fd)
        ours[3] = ours[3] | termios.ECHO if on else ours[3] & ~termios.ECHO
        termios.tcsetattr(fd, termios.TCSANOW, ours)
        try:
            yield
        finally:
            termios.tcsetattr(fd, termios.TCSANOW, before)

    def key(self, *, fresh: bool = False) -> str:
        """One key. `fresh` first throws away what was typed before the question was shown."""
        fd = sys.stdin.fileno()
        before = termios.tcgetattr(fd)
        try:
            tty.setcbreak(fd, termios.TCSANOW)
            if fresh:
                termios.tcflush(fd, termios.TCIFLUSH)
                self.ahead = b""
            raw, self.ahead = (self.ahead[:1], self.ahead[1:]) if self.ahead else (os.read(fd, 1), b"")
            if raw == b"\x1b" and select.select([fd], [], [], 0.05)[0]:
                raw += os.read(fd, 8)
        finally:
            termios.tcsetattr(fd, termios.TCSANOW, before)
        if raw in (b"", b"\x04"):
            return "quit"
        return _KEYS.get(raw, raw.decode(errors="replace") if raw[:1] != b"\x1b" else "")

    def line(self, prompt: str, *, paste: bool = False, start: str = "") -> str:
        """Typed text. Only q, Esc, Ctrl-C or Ctrl-D go back, as ""; an empty line asks again.

        Enter ends it. With `paste`, a paste may have several lines; Enter after it ends it.
        `start` is there as if it was just typed.
        """
        fd = sys.stdin.fileno()
        before = termios.tcgetattr(fd)
        try:
            tty.setcbreak(fd, termios.TCSANOW)
            sys.stdout.write("" if self.simple else "\x1b[?2004h")
            while True:
                try:
                    raw = self._typed(fd, prompt, paste, start)
                except KeyboardInterrupt:
                    raw = None
                answer = text.clean(raw or "", multiline=paste).strip()
                if raw is None or answer in ("q", "Q"):
                    self.say("")
                    return ""
                if answer:
                    self.say("")
                    return answer
                self.say("", "Nothing was typed. Type an answer, or q to go back.")
        finally:
            sys.stdout.write("" if self.simple else "\x1b[?2004l")
            sys.stdout.flush()
            termios.tcsetattr(fd, termios.TCSANOW, before)

    def _typed(self, fd: int, prompt: str, paste: bool, start: str = "") -> str | None:
        """Read up to Enter and show it; None means go back."""
        typed, shown = start, codecs.getincrementaldecoder("utf-8")("replace")
        pasting = False

        def write(value: str) -> None:
            sys.stdout.write(value)
            sys.stdout.flush()

        def soon() -> bool:
            return bool(self.ahead or select.select([fd], [], [], 0.05)[0])

        def byte() -> bytes:
            if not self.ahead:
                self.ahead = os.read(fd, 65536)
            one, self.ahead = self.ahead[:1], self.ahead[1:]
            return one

        write(prompt + text.clean(start, multiline=True))
        while True:
            one = byte()
            if one in (b"", b"\x04") and not pasting:
                return None
            if one == b"\x1b":
                if not soon():
                    return None
                sequence = byte()
                if sequence in (b"[", b"O"):
                    while soon():
                        last = byte()
                        sequence += last
                        if b"@" <= last <= b"~":
                            break
                if sequence in (b"[200~", b"[201~"):
                    pasting = sequence == b"[200~"
                elif not pasting:
                    write("\n")
                    self.say("Arrow and function keys do not work here.")
                    write(prompt + text.clean(typed))
                continue
            if one in (b"\r", b"\n"):
                # Without marks around a paste, more text right behind the line means a paste.
                if not pasting and not (paste and typed.strip() and soon()):
                    return typed
                one = b"\n" if paste else b" "
            if one in (b"\x7f", b"\x08", b"\x15") and not pasting:
                typed = typed[:-1] if one != b"\x15" else ""
                write("\n" + prompt + text.clean(typed.rpartition("\n")[2]) if one == b"\x15" or not typed
                      or text.cells(prompt + typed) + 2 > self.columns else "\b \b")
                continue
            char = shown.decode(one)
            typed += char
            write(char if char == "\n" else text.clean(char))

    def yes(self, question: str) -> bool:
        while True:
            self.say("", question + "  [y] yes   [n] no")
            key = self.key(fresh=True)
            if key in ("y", "Y", "n", "N", "q", "back", "quit"):
                return key in ("y", "Y")
            self.say("Press y or n.")

    def pause(self) -> None:
        self.say("", dim("Press a key to go on."))
        self.key(fresh=True)


def reach(entry: Entry) -> str:
    return f"{entry.waiting} ({len(entry.items)} tasks)" if len(entry.items) > 1 else entry.waiting


def running(entry: Entry) -> str:
    if entry.kind == "session":
        return f"you started it {text.ago(text.parse_time(entry.started))}"
    return f"started {text.ago(text.parse_time(entry.started))}, may still be running"


FAILED_STEP = re.compile(r"Step (\d{1,2}) of \d{1,2} failed")
STATUS = re.compile(r"exit status (\d{1,3})")


def walk_label(entry: Entry) -> str:
    total = len(entry.steps)
    if entry.at_step >= total:
        return "finish it, all steps were shown"
    return f"go on at step {entry.at_step + 1} of {total}" if entry.at_step else (
        f"start, {total} steps" if total > 1 else "start")


def asked_words(entry: Entry) -> str:
    """Who has the open question, or why it waits."""
    now = question.status(entry)
    return f"you asked: {text.clip(now.words, 60)}" if now and entry.open_question else ""


def badge(entry: Entry) -> str:
    if entry.started:
        return "you started it" if entry.kind == "session" else "started, no result yet"
    if entry.open_question:
        step = FAILED_STEP.match(entry.open_question["question"])
        if step:
            return f"stopped at step {step[1]}, {asked_words(entry).removeprefix('you asked: ')}"
        return asked_words(entry)
    if entry.failed:
        return "last try failed"
    if entry.left:
        return "partly done"
    if entry.blanks:
        return "incomplete"
    if entry.doubt:
        return "probably not needed" if entry.doubt["reason"].startswith("Probably") else "may be out of date"
    if entry.at_step:
        at = min(entry.at_step + 1, len(entry.steps))
        return ("answered, " if question.status(entry) else "") + f"step {at} of {len(entry.steps)}"
    if question.status(entry):
        return "answered"
    if entry.stale:
        return "may be out of date"
    return ""


class App:
    def __init__(self, store: Store, library: Library, terminal: Terminal | None = None) -> None:
        self.store, self.library, self.term = store, library, terminal or Terminal()
        self.entries: list[Entry] = []
        self.others = 0
        self.unreadable: list[dict[str, Any]] = []
        self.left: list[Entry] = []  # left to their authors, who have not taken them yet
        self.news: list[tuple[str, str, str]] = []
        self.show_later = self.only_quick = False
        self.place = 0
        self.notice = ""  # why the last key did nothing, shown once
        self.on_screen = range(0)
        self.skipped = ""  # which steps a finished walk left out, for the record
        self.own_status = 0  # how the check of the author ended
        self.passed_over = False  # whether one of them failed
        self.facts: dict[str, Any] = {}  # what the finished walk ran, skipped and saw fail, for programs
        self.warnings: list[str] = []  # what the steps of the open entry need and is not here

    # The list

    def run(self) -> int:
        with self.term.echo(False):
            return self._loop()

    def _loop(self) -> int:
        self.term.say("Reading the list...")
        self.refresh()
        while True:
            shown = self.visible()
            self.place = min(self.place, max(len(shown) - 1, 0))
            self.draw_list(shown)
            self.notice = ""
            before = self.place
            key = self.term.key()
            if key in ("q", "quit", "back"):
                return 0
            if key == "up":
                self.place = max(self.place - 1, 0)
            elif key == "down":
                self.place = min(self.place + 1, max(len(shown) - 1, 0))
            elif key in ("page up", "page down"):
                step = max((self.term.height - 10) // 3, 1)
                self.place = min(max(self.place + (step if key == "page down" else -step), 0), max(len(shown) - 1, 0))
            elif key == "l" and any(e.later for e in self.entries):
                self.show_later = not self.show_later
            elif key == "f" and (self.only_quick or self.some_quick()):
                self.only_quick, self.place = not self.only_quick, 0
            elif key == "u":
                try:
                    self.settled()
                except StoreError as exc:
                    self.notice = f"That did not work ({exc.code}). Nothing changed that is known; try r."
            elif key == "/" and self.entries:
                self.find()
            elif key == "r":
                self.term.say("Reading the list...")
                try:
                    self.refresh()
                except Unreachable:
                    self.notice = "The server cannot be reached. This is the list as it was read before; try r again later."
            elif shown and key == "enter":
                self.open(shown[self.place])
            elif key.isascii() and key.isdigit():
                number = self.number(key, max((e.number for e in shown), default=0))
                place = next((i for i, e in enumerate(shown) if e.number == number), None)
                if place is not None:
                    self.place = place
                    self.open(shown[place])
                else:
                    self.notice = "There is no entry with that number here, so nothing was opened."
                continue
            else:
                self.notice = {"l": "Nothing is put off until later.", "enter": "There is no entry to open.",
                               "/": "There is no entry to find.",
                               "f": f"Either nothing or everything here takes {QUICK} minutes or less.",
                               }.get(key, "That key does nothing here.")
            if key in ("up", "down", "page up", "page down") and self.place == before:
                self.notice = "There is nothing more in that direction."

    def number(self, typed: str, most: int) -> int:
        """A number of any length: wait for more digits only while one could follow."""
        while 0 < int(typed) * 10 <= most:
            self.term.say(f"Open number {typed}: Enter, or another digit")
            key = self.term.key()
            if key == "enter":
                break
            if not (key.isascii() and key.isdigit()):
                return 0
            typed += key
        return int(typed) if 1 <= int(typed) <= most else 0

    def refresh(self, *, keep: bool = False) -> None:
        """Read the list. `keep`, after one entry was handled: the others keep their numbers and are not checked again."""
        self.news = []
        numbers = {e.key: e.number for e in self.entries} if keep else {}
        if not keep:
            self.library.forget()
        loaded = self.store.load()
        self.entries, self.others, self.unreadable = loaded.waiting, len(loaded.others), loaded.unreadable
        self.left = [e for e in loaded.entries if e.delegated]
        if not keep:
            self.close_finished()
        self.give_numbers(numbers)
        self.store.save_copy(self.entries)

    def give_numbers(self, numbers: dict[str, int]) -> None:
        self.entries.sort(key=lambda e: bool(e.later))
        for entry in self.entries:
            entry.number = numbers.get(entry.key, 0) or max(numbers.values(), default=0) + 1
            numbers[entry.key] = entry.number
        self.entries.sort(key=lambda e: e.number)

    def settled(self) -> None:
        """What left the list without the user, and the way to bring it back."""
        self.term.say("Reading...")
        self.left = [e for e in self.store.load().entries if e.delegated]
        left = self.left[:9]
        found = self.store.recently_settled()[:9 - len(left)]
        self.term.clear()
        if left:
            self.term.say(bold("Left to their authors, who have not taken them yet"), "")
            for number, entry in enumerate(left, 1):
                self.term.say(*quote(f"{number}. {entry.title}", self.term.width),
                              *map(dim, quote(f"   Name: {entry.key}. {(entry.delegated or {})['note']}", self.term.width)), "")
        self.term.say(*settled_lines(found, self.term.width, len(left) + 1))
        if not found and not left:
            self.term.pause()
            return
        self.term.say("", bold("[number] bring it back   [any other key] back"))
        key = self.term.key(fresh=True)
        if not (key.isascii() and key.isdigit() and 1 <= int(key) <= len(left) + len(found)):
            return
        if int(key) <= len(left):
            entry = left[int(key) - 1]
            self.page(entry)
            if self.term.yes("Take it back? It waits for you again."):
                self.store.take_back(entry)
                self.refresh(keep=True)
                self.notice = "It is back on the list."
            return
        entry, _ = found[int(key) - 1 - len(left)]
        self.page(entry)
        if self.term.yes("Put it back on the list? No program will take it off again."):
            self.store.bring_back(entry)
            self.refresh(keep=True)
            self.notice = "It is back on the list."

    def on_opening(self, entry: Entry) -> bool:
        """Look again before the user starts. True if it was settled and has left the list."""
        if entry.done_when and "cannot_check" not in entry.done_when[0] or entry.action:
            self.page(entry)
            self.term.say("Looking whether it is still needed...")
            verdict = settled.judge(entry, settled.Sources(self.library, 5))
            if verdict.doubt:
                entry.doubt = {"reason": verdict.doubt, "at": text.stamp(text.now())}
            if verdict.settled:
                self.term.say("This is settled already:")
                self.term.quote(verdict.settled)
                self.show_notes(entry)
                if self.term.yes("Take it off the list?"):
                    self.store.done(entry, f"Already settled: {verdict.settled}", by_user=True,
                                    facts={"how": "nothing", "checked": "passed"})
                    return True
        self.warnings = settled.dry_check(entry)
        return False

    def visible(self) -> list[Entry]:
        self.only_quick = self.only_quick and self.some_quick()
        ready = [e for e in self.entries if not e.later and (e.minutes <= QUICK or not self.only_quick)]
        return ready + ([e for e in self.entries if e.later] if self.show_later else [])

    def some_quick(self) -> bool:
        """Whether showing only the quick ones would leave some and hide some."""
        return len({e.minutes <= QUICK for e in self.entries if not e.later}) == 2

    def find(self) -> None:
        """Go to the entry that a message names: open it, or choose the next one if several fit."""
        wanted = self.term.line("Find a name or words from the title, q goes back > ").casefold()
        if not wanted:
            return
        hits = [e for e in self.entries if e.key == wanted] or [
            e for e in self.entries if all(w in f"{e.key} {text.clean(e.title)}".casefold() for w in wanted.split())]
        if not hits:
            self.notice = "No open entry has that in its name or title."
            return
        shown = self.visible()
        if any(e not in shown for e in hits):
            self.only_quick, self.show_later = False, self.show_later or any(e.later for e in hits)
            shown = self.visible()
        places = [i for i, e in enumerate(shown) if e in hits]
        self.place = next((i for i in places if i > self.place), places[0])
        if len(hits) == 1:
            self.open(hits[0])
        else:
            self.notice = f"{len(hits)} entries fit; one is chosen. Find again for the next one."

    def close_finished(self) -> None:
        """Entries that wait only for the check of their reviewed action: the same rule as in the sweep.

        Other conditions need the network and are left to the sweep and to opening the entry.
        """
        candidates = [e for e in self.entries if e.action and all("action_check" in c for c in settled.conditions(e))]
        if not candidates:
            return
        self.term.say("Checking what is already done...")
        sources = settled.Sources(self.library)
        with ThreadPoolExecutor(4) as pool:
            for entry, answer in zip(candidates, pool.map(lambda e: settled.ask(e, sources), candidates)):
                verdict = settled.conclude(entry, answer)
                if verdict.doubt:
                    entry.doubt = {"reason": verdict.doubt, "at": text.stamp(text.now())}
                if not verdict.settled:
                    continue
                try:
                    self.store.settle(entry, verdict.settled)
                except StoreError:
                    continue
                self.entries.remove(entry)
                self.news.append((answer.effect, entry.title, answer.seen))

    def draw_list(self, shown: list[Entry]) -> None:
        width = self.term.width
        after: list[str] = []
        for effect, title, evidence in self.news[:2]:
            after += ["Taken off the list, because this is already done:", *quote(effect, width)[:3],
                      *quote(f"asked as: {title}; check: {evidence}", width)[:2]]
        if len(self.news) > 2:
            after.append(f"... and {len(self.news) - 2} more that were already done")
        after += unreadable_rows(self.unreadable[:2], len(self.unreadable), width)
        if self.others:
            word = "request" if self.others == 1 else "requests"
            after.append(dim(f"{self.others} {word} from other tools: agentops todo --others"))
        if self.left:
            after.append(dim(f"{len(self.left)} left to {'its author' if len(self.left) == 1 else 'their authors'}: "
                             "u shows and takes back"))
        later = sum(bool(e.later) for e in self.entries)
        keys = ["up/down choose", "number or Enter open"] if shown else []
        if later:
            keys.append("l hide later" if self.show_later else f"l show {later} for later")
        if shown:
            keys.append("/ find")
        if self.only_quick or self.some_quick():
            keys.append("f show all" if self.only_quick else "f only the quick ones")
        keys.append("u settled without you")
        after += ["", *(map(bold, text.wrap(self.notice, width)) if self.notice else []),
                  *map(dim, text.beside([*keys, "r read again", "q quit"], width))]
        self.term.clear()
        self.term.say(*list_lines(self.entries, width, shown=shown, place=self.place,
                                  room=max(self.term.height - 1 - len(after), 1)), *after)

    # One entry

    def page(self, entry: Entry) -> None:
        self.term.clear()
        self.term.say(*map(bold, quote(entry.title, self.term.width)), "")

    def open(self, entry: Entry) -> None:
        try:
            if self.on_opening(entry):
                self.refresh(keep=True)
                return
        except StoreError as exc:
            self.notice = f"It could not be recorded ({exc.code}). Read the list again with r."
            return
        ready, problem = None, ""
        if entry.action:
            try:
                ready = self.library.prepare(entry.action)
            except (ActionError, OSError) as exc:
                problem = str(exc)
        top, moved_from = 0, None
        while True:
            keys = entry_keys(entry, bool(ready and ready.action.run))
            top, up, down = self.draw_entry(entry, ready, problem, keys, top)
            if top == moved_from:
                self.notice = "There is nothing more in that direction."
                self.draw_entry(entry, ready, problem, keys, top)
            self.notice, moved_from = "", None
            key = self.term.key()
            if key in ("q", "quit", "back"):
                return
            if key in ("up", "down", "page up", "page down"):
                moved_from = top
                top += {"up": -1, "down": 1, "page up": -up, "page down": down}[key]
                continue
            if entry.kind == "session":
                from . import sitting
                own = sitting.KEYS.get(key)
                step = partial(own, self) if own else {"s": self.skip, "a": self.ask, "c": self.copy,
                                                       "m": self.not_mine}.get(key)
            else:
                step = {"d": self.do, "h": self.by_hand, "s": self.skip, "a": self.ask, "c": self.copy,
                        "m": partial(self.not_mine, ready=ready),
                        "enter": self.walk}.get(key)
            if entry.kind == "decide" and key.isascii() and key.isdigit() and 1 <= int(key) <= len(entry.options):
                step = partial(self.decide, chosen=int(key))
            elif step is None or not any(k.casefold().startswith(f"[{key}]") for k in keys):
                self.notice = why_not(entry, key)
                continue
            self.page(entry)
            try:
                leave = step(entry)
            except Unreachable as exc:
                self.term.say("", f"The server did not answer ({exc}).",
                              "It may or may not have been recorded. Read the list again with r before repeating.")
                self.term.pause()
                return
            except StoreError as exc:
                changed = exc.code in ("revision-conflict", "request-not-open", "changed", "not-found")
                self.term.say("", "This entry changed in the meantime. Nothing was recorded; look at it again."
                              if changed else f"It could not be recorded ({exc.code}):")
                if not changed:
                    self.term.quote(exc)
                self.term.pause()
                leave = changed
            if leave:
                self.refresh(keep=True)
            if leave or key == "enter" and entry.kind != "session":  # the walk has its own way to come back here later
                return

    def fits(self, entry: Entry, rows: list[str]) -> bool:
        """Whether a page with these rows under the title shows all of it at once.

        What the user agrees to must not have scrolled away above the question.
        """
        title = quote(entry.title, self.term.width)
        return sum(map(self.term.rows, [*title, "", *rows])) < self.term.height

    def draw_entry(self, entry: Entry, ready: Ready | None, problem: str, keys: list[str],
                   top: int) -> tuple[int, int, int]:
        width = self.term.width
        foot = ["", *(map(bold, text.wrap(self.notice, width)) if self.notice else []),
                *map(bold, text.beside(keys, width, "  "))]
        body = entry_lines(entry, width, ready=ready, problem=problem)
        if self.warnings:
            body = ["It may not open here" if entry.kind == "session" else "Its steps may not work here", *(row for w in self.warnings for row in quote(w, width)), "", *body]
        return self.draw(entry_head(entry, width), body, foot, top)

    def draw(self, head: list[str], body: list[str], foot: list[str], top: int) -> tuple[int, int, int]:
        """Head and keys always stay; only the text between them moves.

        Returns the first line shown and how many lines a page up and a page down are.
        """
        tall = [self.term.rows(row) for row in body]
        room = max(self.term.height - 2 - len(head) - len(foot), 3)

        def fits(sizes: list[int]) -> int:
            """How many whole lines fit, but at least one."""
            used = count = 0
            for size in sizes:
                used += size
                if used > room:
                    break
                count += 1
            return max(count, 1)

        top = min(max(top, 0), len(body) - fits(tall[::-1]))
        end = top + fits(tall[top:])
        if end - top < len(body):
            foot = [*foot[:1], dim(f"rows {sum(tall[:top]) + 1}-{sum(tall[:end])} of {sum(tall)}: "
                                   "space and b turn the page"), *foot[1:]]
        self.term.clear()
        self.term.say(*head, *body[top:end], *foot)
        # Which lines are really on the screen: one that is higher than the window has lost its beginning.
        used = sum(map(self.term.rows, [*head, *body[top:end], *foot]))
        self.on_screen = range(top, end) if used < self.term.height else range(0)
        return top, max(fits(tall[:top][::-1]) - 1, 1), max(end - top - 1, 1)

    def copy(self, entry: Entry) -> bool:
        term, found = self.term, entry.commands
        number = "1"
        if len(found) > 1:
            for count, (_, command) in enumerate(found, 1):
                term.say(*command_rows(command, term.width, f"Command {count}, NOT REVIEWED"))
            while True:
                number = term.line(f"Which one? 1 to {len(found)}, q goes back > ")[:9]
                if not number:
                    return False
                if number.isascii() and number.isdigit() and 1 <= int(number) <= len(found):
                    break
                term.say("There is no command with that number.")
        command = found[int(number) - 1][1]
        odd = text.odd_characters(command)
        if odd:
            term.say(f"Not copied: it has {', '.join(odd)}, so what you see may not be what it is. "
                     "Type it yourself, or ask about it with [a].")
        else:
            self.page(entry)
            rows = command_rows(command, term.width, "This is the command, NOT REVIEWED")
            term.say(term.copy(command), "", *rows)
            if not self.fits(entry, [*rows, *[""] * 7]):
                term.say(bold("It is longer than this window: scroll up and read its beginning before you use it."))
        term.pause()
        return False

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
        """Run what is shown, in this terminal."""
        term, line = self.term, dim("-" * min(self.term.width, 60))
        term.say(*command_rows(command, term.width, f"{name} runs now"), line)
        code, output = shell.run(command, folder)
        term.ahead = b""
        term.say(line, bold(f"{name} ended: " + (f"exit status {code}." if code >= 0 else f"stopped by signal {-code}.")))
        return code, output

    def walk(self, entry: Entry) -> bool:
        from .walk import Walk
        return Walk(self, entry).go()

    def send(self, entry: Entry, head: str, output: str, thanks: str) -> bool:
        """Mask, show, confirm and store a question. Of long output the end is kept, because it says most."""
        term = self.term
        words, output = shell.mask(head)[:1500], shell.mask(output)
        most = NOTE - len(self.store.with_notes(entry, "", NOTE))
        if len(words) > most - 250:
            words = words[:most - 256] + " [...]"
        if output:
            words += "\nOutput:\n" if words else ""
            room, start = most - len(words), 0 if words else 600
            words += output if len(output) <= room else f"{output[:start]}\n[...]\n{output[start + 7 - room:]}"
        words = self.store.with_notes(entry, words, NOTE)
        self.page(entry)
        term.say("This will be sent to the server, where agents can read it:")
        term.quote(words)
        # Beside the question, because a long text pushes everything above it off the screen.
        facts = "It is too long to keep whole, so its middle is left out. " if "\n[...]\n" in words else ""
        facts += "What looked like a secret is masked. " if shell.MASK in words else ""
        if not term.yes(facts + "Read it for secrets that are left. Send it?"):
            term.say("Nothing was sent.")
            term.pause()
            return False
        self.store.ask(entry, words)
        term.say(thanks)
        term.pause()
        return True

    def current(self, entry: Entry) -> None:
        """Stop if the entry is no longer the one on the screen."""
        now = self.store.reload(entry)
        if now.revision != entry.revision or now.state != "open":
            raise StoreError("changed", "the entry changed")

    def do(self, entry: Entry) -> bool:
        if entry.kind == "decide":
            return self.decide(entry)
        term, say, width = self.term, self.term.say, self.term.width
        say("Checking that it is still needed...")
        self.current(entry)
        try:
            ready = self.library.prepare(entry.action or {}, fresh=True)
        except (ActionError, OSError) as exc:
            say("This cannot run:")
            term.quote(exc)
            say("Nothing was run. You can do it by hand, or ask with [a].")
            term.pause()
            return False
        outcome = actions.check(ready)
        if outcome.state == "done":
            say("The check says it is already done:")
            term.quote(outcome.detail or "the check passes")
            self.show_notes(entry)
            if entry.failed and not term.yes("The last try failed. Take it off the list as done?"):
                say("Nothing was recorded.")
                term.pause()
                return False
            self.store.done(entry, f"Already done: {outcome.detail or 'the check passes'} ({ready.source()})",
                            by_user=True, facts={"how": "nothing", "checked": "passed", "source": ready.source()})
            say("It is off the list.")
            term.pause()
            return True
        if outcome.state == "unknown":
            say("The check gave no clear answer:")
            term.quote(outcome.detail)
            say("Nothing was run. Try again later, or ask with [a].")
            term.pause()
            return False
        if ready.action.ready:
            able = actions.check(ready, "ready")
            if able.state != "done":
                say("Not possible yet:" if able.state == "not-done" else "It is not clear if this is possible now:")
                term.quote(able.detail or "something it needs is missing")
                say("Nothing was run.")
                term.pause()
                return False
        if entry.started and not term.yes(f"This was {running(entry)}. Go on to run it a second time?"):
            say("Nothing was run.")
            term.pause()
            return False
        plan = plan_lines(ready, width, outcome.detail) + self.note_rows(entry)
        plan += ["", bold("[Enter] run it   [any other key] do not run")]
        if not self.fits(entry, plan):
            say("This window is too small to show what will run. Make it taller and try again. Nothing was run.")
            term.pause()
            return False
        self.page(entry)
        size = term.size
        say(*plan)
        if term.key(fresh=True) != "enter":
            say("Nothing was run.")
            term.pause()
            return False
        if term.size != size:
            say("The window changed its size, so you may not have seen all of it. Nothing was run; try again.")
            term.pause()
            return False
        # What runs is what was shown: the same entry, and main still at the same commit.
        self.current(entry)
        try:
            same = self.library.fetch(ready.repo) == ready.commit and self.library.url(ready.repo) == ready.url
        except ActionError as exc:
            say("", "This cannot be confirmed any more, so nothing was run:")
            term.quote(exc)
            term.pause()
            return False
        if not same:
            say("", f"{ready.repo} changed while you were reading. Nothing was run; open it again to see the new version.")
            term.pause()
            return True
        self.store.start(entry)
        say("", dim("-" * min(width, 60)))
        try:
            with term.echo(True):
                code, trouble = actions.run(ready), ""
        except ActionError as exc:
            code, trouble = -1, str(exc)
        say(dim("-" * min(width, 60)), "Checking the result...")
        after = self._settled(ready) if code == 0 else actions.check(ready)
        detail = after.detail or "the check passes"
        facts = {"how": "action", "status": code, "source": ready.source(),
                 "checked": {"done": "passed", "not-done": "failed"}.get(after.state, "no clear answer")}
        if code == 0 and after.state == "done":
            try:
                self.store.done(entry, f"Done from the list, and checked: {detail} ({ready.source()})", by_user=True,
                                facts=facts)
            except Unreachable:
                say(bold("Done, but the server did not answer, so it is not recorded."),
                    "Do not run it again. It stays on the list as started. When the server is back, press [d]: "
                    "the check comes first, finds it done and records it.")
                term.pause()
                return True
            say(bold("Done."))
            term.quote(detail)
            say("Way back:")
            term.quote(ready.action.way_back)
            term.pause()
            return True
        what = trouble or (f"the command ended with an error (code {code})" if code else "the command ended normally")
        state = {"done": "but the check passes", "not-done": "and the check says it is not done",
                 "unknown": "and the check gave no clear answer"}[after.state]
        note = f"{what[0].upper()}{what[1:]}, {state}" + (f": {after.detail}" if after.detail else ".")
        say(bold("It did not work." if after.state == "not-done" else "Not clear if it worked."))
        term.quote(note)
        say("Way back:")
        term.quote(ready.action.way_back)
        say("It stays on the list. Next: read the output above, then try again or ask with [a].")
        self.store.failed(entry, note, facts)
        term.pause()
        return True

    def _settled(self, ready: Ready) -> Outcome:
        """Some effects need a moment; look again until the reviewed limit."""
        end = time.monotonic() + ready.action.settle_seconds
        outcome = actions.check(ready)
        while outcome.state != "done" and time.monotonic() < end:
            time.sleep(min(3, max(end - time.monotonic(), 0)))
            outcome = actions.check(ready)
        return outcome

    def decide(self, entry: Entry, chosen: int = 0) -> bool:
        term, say = self.term, self.term.say
        if not chosen:
            say(*question_rows(entry, term.width))
        while not chosen:
            answer = term.line("> ")
            if not answer:
                return False
            if not (answer.isascii() and answer.isdigit()):
                if len(answer) <= 600:
                    break
                say("It was not taken: it is longer than 600 characters. Type a shorter one, or q to go back.")
                continue
            if 1 <= int(answer[:9]) <= len(entry.options):
                chosen = int(answer[:9])
            else:
                say(f"There is no option {answer[:9]}. Type another number, or q to go back.")
        if chosen:
            answer = text.clean(entry.options[chosen - 1]["label"])
        say("", "Your decision:")
        term.quote(answer)
        if chosen:
            say("What its author says will follow:")
            term.quote(entry.options[chosen - 1]["outcome"])
        self.show_notes(entry)
        if not term.yes("Record it?"):
            say("Nothing was recorded.")
            term.pause()
            return False
        self.store.done(entry, f"Decision: {answer}" + (f"\n{self.skipped.strip()}" if self.skipped else ""), by_user=True,
                        facts={"how": "decision", "option": chosen, **self.facts})
        say("Recorded. Work that waited for it can go on.")
        term.pause()
        return True

    def by_hand(self, entry: Entry) -> bool:
        term, say = self.term, self.term.say
        proof, facts = "", {"how": "hand", "checked": "no", **self.facts}
        if entry.action:
            say("Checking the result...")
            try:
                ready = self.library.prepare(entry.action, fresh=True)
                outcome = self._settled(ready)
            except (ActionError, OSError) as exc:
                outcome = Outcome("unknown", str(exc))
            if outcome.state == "not-done":
                say(bold("The check says it is not done yet."))
                term.quote(outcome.detail)
                say("Nothing was recorded.")
                term.pause()
                return False
            if outcome.state == "done":
                proof = f"Done by hand, and checked: {outcome.detail or 'the check passes'} ({ready.source()})"
                facts |= {"checked": "passed", "source": ready.source()}
            else:
                say("The check gave no clear answer:")
                term.quote(outcome.detail)
        else:
            proof = self._own_check(entry)
            if proof:
                facts["checked"] = "failed" if self.own_status else "passed"
            say("You should now see:" if proof else "There is no automatic check for this one. You should now see:")
            term.quote(entry.expected)
        self.show_notes(entry)
        if not proof or not entry.action:
            if not term.yes("Record it as done on your word?"):
                say("Nothing was recorded.")
                term.pause()
                return False
            proof = "Done by hand, on the user's word; " + (proof or "not checked.")
        if self.passed_over:
            proof = "Closed by the user although not every step worked. " + proof
        self.store.done(entry, proof + self.skipped, by_user=True, facts=facts)
        self.store.forget_walk(entry)
        say("Recorded as done.")
        term.pause()
        return True

    def _own_check(self, entry: Entry) -> str:
        """Offer to run the check that the author wrote; its result is shown, and the user judges it."""
        given = ["$" + s["gives"]["name"] for s in entry.steps if s.get("gives")]
        if not entry.check or text.odd_characters(entry.check) or shell.missing(entry.check, carried=given):
            return ""
        term = self.term
        folder, why = self.folder(entry)
        if folder is None:
            term.say(*command_rows(entry.check, term.width, "Its check, NOT REVIEWED"), why, "")
            return ""
        rows = [*command_rows(entry.check, term.width, "Its check, NOT REVIEWED"), "",
                bold("[Enter] run the check   [any other key] go on without it")]
        self.page(entry)
        if not self.fits(entry, rows):
            term.say("This window is too small to show all of the entry's check, so it was not run.")
            return ""
        size = term.size
        term.say(*rows)
        if term.key(fresh=True) != "enter":
            return ""
        if term.size != size:
            term.say("The window changed its size, so you may not have seen all of the check. It was not run.")
            return ""
        self.current(entry)
        code, _ = self.execute(entry.check, folder, "The check")
        self.own_status = code
        term.say("")
        return f"its author's check ended with {'exit status' if code >= 0 else 'signal'} {abs(code)}."

    def skip(self, entry: Entry) -> bool:
        say = self.term.say
        say("Until when? For example 3d, 2w, friday or 2027-01-31. Type never to drop it. q goes back.")
        while True:
            answer = self.term.line("> ")
            if not answer:
                return False
            if answer.casefold() == "never":
                reason = self.typed("Why not? The author will see this. q goes back. > ", 600, paste=False)
                if not reason:
                    return False
                say("It leaves the list for good, with this reason:")
                self.term.quote(reason)
                self.show_notes(entry)
                if not self.term.yes("Drop it?"):
                    say("Nothing was recorded.")
                    self.term.pause()
                    return False
                self.store.close_for_good(entry, reason)
                say("Dropped. It will not come back without a new reason.")
                break
            when = text.until(answer)
            if when is not None:
                self.store.later(entry, text.stamp(when))
                say(f"It comes back on {text.day(when)}.")
                break
            say("That is not a day in the future that I understand. Try again, or q to go back.")
        self.term.pause()
        return True

    def not_mine(self, entry: Entry, ready: Ready | None = None) -> bool:
        """Leave it to the author, and say if it should not have been asked at all."""
        term, person = self.term, needs_person(entry, ready)
        self.current(entry)
        term.say("Not yours to decide or do. What fits?", "")
        if person:
            term.say("[1] is not offered: only you can do this step, or it is not clear that anyone else can.",
                     "[2] Find a way without me, or explain why it needs me.")
        else:
            term.say("[1] You decide: its author makes this choice.",
                     "[2] You could already decide this: the same, and its author learns that it did not have to ask.")
        term.say("", bold(("[2]" if person else "[1] or [2]") + "   [any other key] back"))
        key = term.key(fresh=True)
        if key not in (("2",) if person else ("1", "2")):
            return False
        remark = self.agree(entry, [bold("Find a way without me, or explain why it needs me." if person else
                                         "You could already decide this." if key == "2" else "You decide."),
                                    *left_rows(entry, person, term.width)], "take it off the list", "remark")
        if remark is None:
            return False
        self.store.delegate(entry, person=person, could_have=key == "2" and not person, remark=remark)
        term.say("Recorded. It is off the list, and its author sees this.",
                 "Until its author takes it, you can take it back: u on the list.")
        term.pause()
        return True

    def note_rows(self, entry: Entry) -> list[str]:
        """What the user noted at the steps: it goes into whatever is recorded next."""
        notes = self.store.notes(entry)
        return ["Your notes at the steps go with it:", *quote(notes, self.term.width)] if notes else []

    def show_notes(self, entry: Entry) -> None:
        rows = self.note_rows(entry)
        if rows:
            self.term.say(*rows)

    def typed(self, prompt: str, most: int, *, paste: bool = True) -> str:
        """A few words of the user as they will be kept: without what looks like a secret. "" goes back."""
        words = self.term.line(prompt, paste=paste)
        while len(words) > most:
            self.term.say(f"It was not taken: it is {len(words) - most} characters too long, of at most {most}.",
                          "Shorten it: Backspace takes off the end, Ctrl-U all of it. Esc goes back.")
            words = self.term.line(prompt, paste=paste, start=words)
        return shell.mask(words)

    def agree(self, entry: Entry, rows: list[str], yes: str, name: str) -> str | None:
        """Show what will be recorded and ask, with room for a few words. None: nothing is to be recorded."""
        term, words = self.term, ""
        while True:
            self.page(entry)
            term.say(*rows)
            if words:
                term.say(f"Your {name}:")
                term.quote(words)
            self.show_notes(entry)
            term.say("", *map(bold, text.beside([f"[y] {yes}", f"[r] {'change the' if words else 'add a'} {name}", "[n] back"],
                                                term.width, "  ")))
            answer = term.key(fresh=True)
            if answer in ("n", "N", "q", "back", "quit"):
                term.say("Nothing was recorded.")
                term.pause()
                return None
            if answer == "r":
                words = self.typed(f"Your {name}, q goes back > ", 600) or words
            elif answer in ("y", "Y"):
                return words

    def partly(self, entry: Entry, place: str = "") -> bool:
        """A part is done: keep it on the list, with what is left."""
        term = self.term
        left = self.typed("What is left? Its author sees this. q goes back > ", 600)
        if not left:
            return False
        term.say("It stays on the list as partly done. Left to do:")
        term.quote(left)
        self.show_notes(entry)
        if not term.yes("Record it?"):
            term.say("Nothing was recorded.")
            term.pause()
            return False
        self.store.partly(entry, left + (f" (at {place})" if place else ""), {"at": place} if place else None)
        term.say("Recorded.")
        term.pause()
        return True

    def ask(self, entry: Entry, place: int | None = None) -> bool:
        term = self.term
        if entry.open_question and not term.yes("Your last question has no answer yet. Ask another one?"):
            return False
        term.say("What do you want to know" + (", or what is wrong with this step" if place is not None else "")
                 + "? The answer will appear at this entry.",
                 "A paste may have several lines. Enter ends it, q goes back.")
        question = term.line("> ", paste=True)
        if not question:
            return False
        if place is not None:
            question = f"About step {place + 1}: {question}"
        if self.store.notes(entry) or "\n" in question or shell.mask(question) != question or len(question) > NOTE:
            return self.send(entry, "", question, "Asked. The entry stays on the list.")
        self.store.ask(entry, question)
        term.say("Asked. The entry stays on the list.")
        term.pause()
        return True


# Drawing

def entry_keys(entry: Entry, can_run: bool) -> list[str]:
    """The keys that the page of this entry offers. `can_run`: it has a reviewed action to run."""
    if entry.kind == "session":
        start = "go on" if entry.started or entry.left else "start it"
        return [f"[Enter] {start}", *(["[c] copy"] if entry.open else []), "[d] done", "[w] partly done", "[s] not now",
                "[m] not mine", "[a] ask", "[q] back"]
    keys = [f"[Enter] {walk_label(entry)}"] if entry.steps else []
    if entry.kind == "decide" or can_run:
        keys.append("[d] decide" if entry.kind == "decide" else "[d] do it now")
    if entry.commands:
        keys.append("[c] copy")
    if entry.kind != "decide":
        keys.append("[h] done by hand")
    return [*keys, "[s] skip", "[m] not mine", "[a] ask", "[q] back"]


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


def question_rows(entry: Entry, width: int) -> list[str]:
    return [*option_rows(entry, width), "", "Type the number of your choice, or your own answer. q goes back."]


def why_not(entry: Entry, key: str) -> str:
    """Why a key does nothing on the page of this entry."""
    if entry.kind == "session" and key in ("h", "x", "r"):
        return "Something to sit down for: Enter starts it, d is done, w partly done, s not now, a asks."
    if entry.kind == "decide":
        if key.isdigit():
            return f"There is no option {key}."
        if key in ("enter", "h"):
            return "This is a decision: press the number of an option, or d to type your own answer."
    if key == "d":
        return "There is no reviewed action to run here. Do it by hand, then press h."
    if key == "c":
        return "This entry has no command to copy."
    if key in ("r", "x") and entry.steps:
        return "Press Enter to go through the steps: there you can run each one, or report what is wrong."
    if key.isdigit():
        return "A number opens an entry on the list. Go back with q first."
    return ("Enter" if key == "enter" else "That key") + " does nothing here. The keys below do."


def list_lines(found: list[Entry], width: int, *, shown: list[Entry] | None = None, place: int | None = None,
               room: int = 0) -> list[str]:
    """The list. On the screen the entry at `place` is told in full; without a place all are, by name and not by number."""
    ready = [e for e in found if not e.later]
    shown = ready if shown is None else shown
    head = "Nothing waits for you." if not ready else (
        "1 thing waits for you" if len(ready) == 1 else f"{len(ready)} things wait for you")
    if ready:
        head += f", about {text.effort(sum(e.minutes for e in ready))} in all"
        quick = sum(e.minutes <= QUICK for e in ready)
        if 0 < quick < len(ready):
            head += f"; {quick} take{'s' if quick == 1 else ''} {QUICK} min or less"
    if len(found) > len(ready):
        head += f" ({len(found) - len(ready)} for later)"
    lines: list[str] = [*map(bold, text.wrap(head, width)), ""]
    each = 3 if width >= 70 else 4

    def facts_of(entry: Entry) -> str:
        mark = f"back on {text.day(text.parse_time(entry.later))}" if entry.later else badge(entry)
        return (f"{mark} *  " if mark else "") + f"{KIND_WORDS[entry.kind]}, {text.effort(entry.minutes)}"

    def told(entry: Entry) -> list[str]:
        since = f", {text.ago(entry.created)}" if entry.created else ""
        cut = width >= 70 and text.cells(text.clean(entry.title) + facts_of(entry)) + 9 > width
        return [*([facts_of(entry)] if cut else []), *text.wrap(f"Waiting: {text.clean(reach(entry))}", width - 7), *text.wrap(f"Name: {entry.key}{since}", width - 7)]

    first, last = 0, len(shown)
    if room and place is not None and len(lines) + each * len(shown) > room:
        fits = max((room - len(lines) - 2 - (len(told(shown[place])) - 1 if shown else 0)) // each, 1)
        first = min(max(place - fits // 2, 0), max(len(shown) - fits, 0))
        last = first + fits
    if first:
        lines.append(dim(f"... {first} more above"))
    for number, entry in enumerate(shown[first:last], first + 1):
        chosen = number - 1 == place
        rows, facts = told(entry) if chosen or place is None else [], facts_of(entry)
        if rows and rows[0] == facts:  # beside it the title would be cut
            facts = ""
        lead = f"| {'>' if chosen else ' '}{entry.number or number:>2}  " if place is not None else "| "
        inner = "|      " if place is not None else "|   "
        title = " ".join(text.clean(entry.title).split())
        style = bold if chosen else str
        if width >= 70:
            title = text.clip(title, max(width - len(lead) - text.cells(facts) - 2, 20))
            gap = " " * max(width - len(lead) - text.cells(title) - text.cells(facts), 2)
            lines.append(style(text.clip(lead + title + gap + facts, width)))
        else:
            lines += [style(lead + text.clip(title, width - len(lead))), dim(text.clip(inner + facts, width))]
        under = " ".join(f"Waiting: {text.clean(reach(entry))}".split())
        lines += [*(dim(inner + row) for row in rows or [text.clip(under, width - 7)]), ""]
    if last < len(shown):
        lines.append(dim(f"... {len(shown) - last} more below"))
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
    return rows + [row for part in parts or (value,) for cut in text.whole(part, rows)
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
            now = question.status(entry) if asked is entry.open_question else None
            lines[-1:] = [*(text.wrap(f"No answer yet: {now.words}." if now.state != question.NO_ANSWER else f"{now.words.capitalize()}.", width)
                            if now else ["No answer yet."]), ""]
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


def plan_lines(ready: Ready, width: int, finding: str) -> list[str]:
    lines: list[str] = ["Still needed. The check says:", *quote(finding or "it is not done", width), "",
                        *command_rows(ready.shown("run"), width, "This will run"),
                        *text.wrap(f"on {text.clean(socket.gethostname())} (this machine), in a fresh copy of that commit",
                                   width),
                        "from", *foreign_rows(f"{ready.url}, main at {ready.commit[:10]}", width, ready.url),
                        "What it does", *foreign_rows(ready.what(), width), "Way back", *foreign_rows(ready.action.way_back, width)]
    if ready.action.needs_key:
        lines += map(bold, text.wrap("Have your security key ready: touch it when it blinks.", width))
    if ready.action.needs_terminal:
        lines.append("It may ask you something while it runs.")
    return lines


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
