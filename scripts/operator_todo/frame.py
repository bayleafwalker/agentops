"""One terminal page at a time: read keys, draw a whole page, and give the terminal back as it was.

A page is a list of rows, exactly as high as the window. Only rows that changed are written
again. A command is one unbroken line that the terminal itself wraps, so that a mouse
selection copies it whole; nothing else ever wraps by itself.
"""
from __future__ import annotations

import base64
import os
import re
import select
import signal
import subprocess
import sys
import termios
import time
import tty
from collections.abc import Iterator
from contextlib import contextmanager

from . import text
from .text import quote

_KEYS = {b"\x1b[A": "up", b"\x1b[B": "down", b"\x1b[C": "right", b"\x1b[D": "left", b"\x1bOA": "up", b"\x1bOB": "down",
         b"\x1bOC": "right", b"\x1bOD": "left", b"\x1b[H": "home", b"\x1b[F": "end", b"\x1bOH": "home", b"\x1bOF": "end",
         b"\x1b[1~": "home", b"\x1b[4~": "end", b"\x1b[7~": "home", b"\x1b[8~": "end", b"\x1b[3~": "delete",
         b"\x1b[5~": "page up", b"\x1b[6~": "page down", b"\x1b": "esc", b"\x7f": "backspace", b"\x08": "backspace",
         b"\r": "enter", b"\n": "enter", b"\x04": "quit", b"\x01": "home", b"\x05": "end", b"\x15": "ctrl-u"}
_SEQUENCE = re.compile(rb"\x1b(?:\[[0-?]*[ -/]*[@-~]|O.)", re.S)
_PASTE, _PASTED = b"\x1b[200~", b"\x1b[201~"


class Stopped(BaseException):
    """The terminal went away, or someone ended the program."""

    def __init__(self, number: int) -> None:
        super().__init__(number)
        self.number = number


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


class Piece(Styled):
    """One row of the window that a longer command takes."""
    code = "36"
    whole: Command
    part = 0


class Keys(str):
    """Keys with what they do. The keys are bold, and stand first, so that it reads without colours too."""
    names: tuple[str, ...] = ()


def key_rows(keys: list[tuple[str, str]], width: int) -> list[Keys]:
    rows: list[Keys] = []
    names: list[list[str]] = []
    told: list[str] = []
    for key, label in keys:
        part = f"{key} {label}"
        if told and text.cells(told[-1]) + 3 + text.cells(part) <= width:
            told[-1] += "   " + part
            names[-1].append(key)
        else:
            told.append(part)
            names.append([key])
    for row, found in zip(told, names):
        rows.append(Keys(row))
        rows[-1].names = tuple(found)
    return rows


class Terminal:
    """The window: its size, its keys and its page; plain rows when the terminal is simple."""

    def __init__(self) -> None:
        self.simple = os.environ.get("TERM", "dumb") in ("", "dumb")
        self.colour = not self.simple and "NO_COLOR" not in os.environ
        self.ahead = b""  # typed, but not read as a key yet
        self.pasted = ""  # the text of the last "paste"
        self.pause = 0.0  # seconds without any key before the last one
        self._last = 0.0  # when the last key came
        self._shown: dict[int, tuple[int, object]] = {}
        self._size = os.terminal_size((0, 0))
        self._pipe: tuple[int, int] | None = None
        self._before: list | None = None
        self._resized = False

    # Size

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

    # The terminal as a whole

    @contextmanager
    def session(self) -> Iterator[None]:
        """Take the terminal, and give it back as it was, also after Ctrl-C, a hang-up or a fault."""
        def stop(number: int, _: object) -> None:
            raise Stopped(number)

        def resized(*_: object) -> None:
            self._resized = True
            self.wake()

        def pause(*_: object) -> None:
            self._leave()
            signal.signal(signal.SIGTSTP, signal.SIG_DFL)
            os.kill(os.getpid(), signal.SIGTSTP)
            signal.signal(signal.SIGTSTP, pause)  # here again after `fg`
            self._enter()
            resized()

        self._pipe = os.pipe()
        for end in self._pipe:
            os.set_blocking(end, False)
        wanted = {signal.SIGHUP: stop, signal.SIGTERM: stop, signal.SIGWINCH: resized, signal.SIGTSTP: pause}
        before = {number: signal.signal(number, act) for number, act in wanted.items()}
        try:
            self._enter()
            yield
        finally:
            for number, act in before.items():
                signal.signal(number, act)
            self._leave()
            pipe, self._pipe = self._pipe, None
            for end in pipe:
                os.close(end)

    @contextmanager
    def outside(self) -> Iterator[None]:
        """The normal screen, with echo, for a command that the user starts. Its output stays there."""
        self._leave()
        try:
            yield
        finally:
            self._enter()
            termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)
            self.ahead = b""

    def _enter(self) -> None:
        fd = sys.stdin.fileno()
        self._before = termios.tcgetattr(fd)
        tty.setcbreak(fd, termios.TCSANOW)
        self._write("" if self.simple else "\x1b[?1049h\x1b[?2004h\x1b[?25l\x1b[H\x1b[2J")
        self._shown = {}

    def _leave(self) -> None:
        before, self._before = self._before, None
        if before is None:
            return
        try:
            self._write("" if self.simple else "\x1b[0m\x1b[?7h\x1b[?25h\x1b[?2004l\x1b[?1049l")
        except OSError:  # the window is gone
            pass
        try:
            termios.tcsetattr(sys.stdin.fileno(), termios.TCSANOW, before)
        except (OSError, termios.error):
            pass

    @staticmethod
    def _write(value: str) -> None:
        sys.stdout.write(value)
        sys.stdout.flush()

    # The page

    def draw(self, rows: list[str], cursor: tuple[int, int] | None = None) -> None:
        """Show these rows, one for each row of the window. `cursor`: its row and column, or hidden."""
        above = self.above()
        size = os.terminal_size((self.columns, self.size.lines + len(above)))
        rows = [*above, *rows]
        cursor = (cursor[0] + len(above), cursor[1]) if cursor else None
        if self.simple:
            page = [str(r) for r in rows]
            if self._shown.get(0) != (0, page):
                self._write("\n" + "\n".join(page) + "\n")
                self._shown[0] = (0, page)
            self._size = size
            return
        out = ["\x1b[?25l"]
        if size != self._size:
            out.append("\x1b[0m\x1b[H\x1b[2J")
            self._shown = {}
        shown: dict[int, tuple[int, object]] = {}
        at = 0
        while at < min(len(rows), size.lines):
            row, end = rows[at], at + 1
            if isinstance(row, Piece):
                while end < min(len(rows), size.lines) and isinstance(rows[end], Piece) \
                        and rows[end].whole is row.whole and rows[end].part == row.part + end - at:
                    end += 1
                what: object = ("command", row.part, str(row.whole))
            else:
                what = (getattr(row, "code", ""), getattr(row, "names", ()), str(row))
            shown[at] = (end - at, what)
            if self._shown.get(at) != shown[at]:
                out += [f"\x1b[{n + 1};1H\x1b[2K" for n in range(at, end)]
                out.append(f"\x1b[{at + 1};1H" + self._row(rows[at:end]))
            at = end
        old = {n for start, (tall, _) in self._shown.items() for n in range(start, start + tall)}
        out += [f"\x1b[{n + 1};1H\x1b[2K" for n in sorted(old) if n >= at and n < size.lines]
        self._shown, self._size = shown, size
        if cursor:
            out.append(f"\x1b[{cursor[0] + 1};{min(cursor[1], size.columns - 1) + 1}H\x1b[?25h")
        self._write("".join(out))

    def _row(self, rows: list[str]) -> str:
        row, code = rows[0], getattr(rows[0], "code", "")
        if isinstance(row, Piece):  # the only thing that the terminal may wrap
            line = "".join(rows)
            return "\x1b[?7h" + (f"\x1b[{code}m{line}\x1b[0m" if self.colour else line) + "\x1b[?7l"
        out = str(row)
        if isinstance(row, Keys) and self.colour:
            at, out = 0, ""
            for name in row.names:
                start = row.index(name, at)
                out += row[at:start] + f"\x1b[1m{name}\x1b[0m"
                at = start + len(name)
            out += row[at:]
        elif code and self.colour:
            out = f"\x1b[{code}m{out}\x1b[0m"
        return "\x1b[?7l" + out

    def above(self) -> list[str]:
        """Rows over every page, which the page does not know of."""
        return []

    @property
    def drawn_size(self) -> os.terminal_size:
        return os.terminal_size((self._size.columns, self._size.lines - len(self.above())))

    # Plain rows, outside a page

    def say(self, *rows: str) -> None:
        """Print rows without automatic wrapping, so that no text can reach a row that this tool did not start."""
        self._write("" if self.simple else "\x1b[?7l")
        for row in rows:
            code = getattr(row, "code", "")
            if isinstance(row, Command):
                row = f"\x1b[{code}m{row}\x1b[0m" if self.colour else str(row)
                sys.stdout.write(row + "\n" if self.simple else f"\x1b[?7h{row}\n\x1b[?7l")
                continue
            for part in ([row] if row.startswith("| ") or text.cells(row) <= self.width else text.wrap(row, self.width)):
                sys.stdout.write((f"\x1b[{code}m{part}\x1b[0m" if code and self.colour else part) + "\n")
        self._write("" if self.simple else "\x1b[?7h")

    def quote(self, value: object) -> None:
        self.say(*quote(value, self.width))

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
            return "Copied."
        if os.environ.get("DISPLAY") and give("xclip", "-selection", "clipboard"):
            return "Copied."
        if os.environ.get("TMUX") and give("tmux", "load-buffer", "-w", "-"):
            return "Copied to the tmux buffer (prefix and ] pastes), and to the clipboard if your terminal allows that."
        if self.simple:
            return "Not copied: no clipboard can be reached from here. Select it with the mouse."
        self._write(f"\x1b]52;c;{base64.b64encode(value.encode()).decode()}\x07")
        return "Copied, if your terminal allows it; it gives no answer. If not, select it with the mouse."

    # Keys

    def wake(self) -> None:
        """End the wait for a key, from any thread."""
        if self._pipe:
            try:
                os.write(self._pipe[1], b".")
            except (BlockingIOError, OSError):
                pass

    def forget_typed(self) -> None:
        """Throw away what was typed before the page was there."""
        if self.more(0):
            self._last = time.monotonic()
        termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)
        self.ahead = b""

    def more(self, seconds: float = 0.05) -> bool:
        """Whether something is typed already, or comes this soon."""
        return bool(self.ahead or select.select([sys.stdin.fileno()], [], [], seconds)[0])

    def key(self, timeout: float | None = None) -> str:
        """One key, "paste" with the text in `pasted`, or "tick": the time is up, or something else happened."""
        fd = sys.stdin.fileno()
        end = None if timeout is None else time.monotonic() + timeout
        while not self.ahead:
            if self._resized:
                self._resized = False
                return "tick"
            sources = [fd] + ([self._pipe[0]] if self._pipe else [])
            able = select.select(sources, [], [], None if end is None else max(end - time.monotonic(), 0))[0]
            if fd in able:
                if not self._fill():
                    return "quit"
            elif able:
                try:
                    os.read(sources[1], 4096)
                except BlockingIOError:
                    pass
                return "tick"
            else:
                return "tick"
        key, now = self._next(), time.monotonic()
        self.pause, self._last = now - self._last, now
        return key

    def _fill(self) -> bool:
        try:
            data = os.read(sys.stdin.fileno(), 65536)
        except OSError:
            data = b""
        self.ahead += data
        return bool(data)

    def _next(self) -> str:
        first = self.ahead[:1]
        if first == b"\x1b":
            if len(self.ahead) == 1 and self.more_bytes():
                self._fill()
            while re.fullmatch(rb"\x1b(?:\[[0-?]*[ -/]*|O)", self.ahead) and self.more_bytes():
                self._fill()
            if self.ahead.startswith(_PASTE):
                return self._paste()
            found = _SEQUENCE.match(self.ahead)
            raw = found[0] if found else first
            self.ahead = self.ahead[len(raw):]
            return _KEYS.get(raw, "other")
        size = 1 if first < b"\xc0" else 2 if first < b"\xe0" else 3 if first < b"\xf0" else 4
        while len(self.ahead) < size and self.more_bytes():
            self._fill()
        raw, self.ahead = self.ahead[:size], self.ahead[size:]
        return _KEYS.get(raw) or (raw.decode(errors="replace") if raw >= b" " else "other")

    def more_bytes(self) -> bool:
        return bool(select.select([sys.stdin.fileno()], [], [], 0.05)[0])

    def _paste(self) -> str:
        while _PASTED not in self.ahead:
            if not select.select([sys.stdin.fileno()], [], [], 5)[0] or not self._fill():
                break
        body, _, self.ahead = self.ahead[len(_PASTE):].partition(_PASTED)
        self.pasted = body.decode(errors="replace").replace("\r\n", "\n").replace("\r", "\n")
        return "paste"


class Field:
    """Text that the user types, with the cursor in it. A paste may have several lines."""

    def __init__(self, label: str, start: str = "", *, paste: bool = True) -> None:
        self.label, self.value, self.at, self.paste = label, start, len(start), paste

    def press(self, key: str, term: Terminal) -> str:
        """"done", "back" or "" while it goes on."""
        if key == "paste":
            self._put(text.clean(term.pasted, multiline=self.paste))
        elif key == "enter":
            # Without marks around a paste, more text right behind the line means a paste.
            if self.paste and self.value.strip() and term.more():
                self._put("\n")
            else:
                return "done"
        elif key in ("esc", "quit"):
            return "back"
        elif key == "left":
            self.at = max(self.at - 1, 0)
        elif key == "right":
            self.at = min(self.at + 1, len(self.value))
        elif key == "home":
            self.at = self.value.rfind("\n", 0, self.at) + 1
        elif key == "end":
            end = self.value.find("\n", self.at)
            self.at = len(self.value) if end < 0 else end
        elif key in ("up", "down"):
            self._line(key == "down")
        elif key == "backspace":
            self.value, self.at = self.value[:max(self.at - 1, 0)] + self.value[self.at:], max(self.at - 1, 0)
        elif key == "delete":
            self.value = self.value[:self.at] + self.value[self.at + 1:]
        elif key == "ctrl-u":
            self.value, self.at = "", 0
        elif len(key) == 1:
            self._put(text.clean(key))
        return ""

    def _put(self, words: str) -> None:
        self.value, self.at = self.value[:self.at] + words + self.value[self.at:], self.at + len(words)

    def _line(self, down: bool) -> None:
        lines, line = self.value.split("\n"), self.value.count("\n", 0, self.at)
        column = self.at - (self.value.rfind("\n", 0, self.at) + 1)
        line = min(max(line + (1 if down else -1), 0), len(lines) - 1)
        self.at = sum(len(part) + 1 for part in lines[:line]) + min(column, len(lines[line]))

    def rows(self, width: int, most: int) -> tuple[list[str], int, int]:
        """What to show of it in at most this many rows, and the row and column of the cursor."""
        room = max(width - 3, 10)
        rows = text.fold(self.value + " ", room)
        before = text.fold(self.value[:self.at] + "\0", room)  # the place of the next character
        row, column = len(before) - 1, text.cells(before[-1][:-1])
        first = min(max(row - max(most - 2, 0), 0), max(len(rows) - max(most - 1, 1), 0))
        shown = rows[first:first + max(most - 1, 1)]
        label = self.label + (f" (rows {first + 1}-{first + len(shown)} of {len(rows)})" if len(shown) < len(rows) else "")
        return [bold(text.clip(label, width)), *(f"> {r.rstrip()}" for r in shown)], row - first + 1, column + 2
