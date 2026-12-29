"""A small terminal for tests: what a program drew, as rows of the window."""
from __future__ import annotations

import codecs
import fcntl
import json
import os
import pty
import re
import select
import signal
import struct
import sys
import termios
import time
import traceback
import unicodedata

import pytest

_PART = re.compile(r"\x1b\[(\??)([0-9;]*)([A-Za-z])|\x1b\](.*?)(?:\x07|\x1b\\)|(\x1b.?)|([\x00-\x1f])|([^\x00-\x1f\x1b]+)", re.S)


class Screen:
    def __init__(self, lines: int, columns: int) -> None:
        self.lines, self.columns = lines, columns
        self.modes = {"7": True, "25": True, "1049": False, "2004": False}
        self.normal, self.other = self.blank(), self.blank()
        self.row = self.column = 0
        self.saved = (0, 0)
        self.clipboard: list[str] = []
        self.wrapped: set[int] = set()  # rows that the terminal itself went on to
        self._rest = ""

    def blank(self) -> list[list[str]]:
        return [[" "] * self.columns for _ in range(self.lines)]

    @property
    def cells(self) -> list[list[str]]:
        return self.other if self.modes["1049"] else self.normal

    @property
    def rows(self) -> list[str]:
        return ["".join(row).rstrip() for row in self.cells]

    @property
    def unbroken(self) -> str:
        """The rows as a mouse selection copies them: one that the terminal itself went on with is one line."""
        out = ""
        for number, cells in enumerate(self.cells):
            row = "".join(cells)
            out += row if number in self.wrapped else ("\n" + row)
        return "\n".join(line.rstrip() for line in out.split("\n"))

    @property
    def text(self) -> str:
        return "\n".join(self.rows)

    def feed(self, data: str) -> None:
        data, self._rest = self._rest + data, ""
        cut = data.rfind("\x1b")
        if cut >= 0 and re.fullmatch(r"\x1b(\[[0-9;?]*|\][^\x07]*)?", data[cut:], re.S):
            data, self._rest = data[:cut], data[cut:]
        for private, numbers, kind, clipboard, _, control, words in _PART.findall(data):
            if kind:
                self._control(private, numbers, kind)
            elif clipboard:
                self.clipboard.append(clipboard)
            elif control == "\n":
                self._down()
                self.column = 0  # the line discipline adds the carriage return
            elif control == "\r":
                self.column = 0
            elif control == "\x08":
                self.column = max(self.column - 1, 0)
            for character in words:
                self._put(character)

    def _down(self) -> None:
        if self.row < self.lines - 1:
            self.row += 1
        else:
            self.cells.append([" "] * self.columns)
            del self.cells[0]

    def _put(self, character: str) -> None:
        if unicodedata.combining(character):
            return
        wide = 2 if unicodedata.east_asian_width(character) in "WF" else 1
        if self.column + wide > self.columns:
            if self.modes["7"]:
                self._down()
                self.wrapped.add(self.row)
                self.column = 0
            else:
                self.column = self.columns - wide
        self.cells[self.row][self.column] = character
        if wide == 2:
            self.cells[self.row][self.column + 1] = ""
        self.column += wide

    def _control(self, private: str, numbers: str, kind: str) -> None:
        values = [int(n or 0) for n in numbers.split(";")]
        if private:
            for value in map(str, values):
                if value == "1049" and self.modes[value] != (kind == "h"):
                    if kind == "h":
                        self.saved, self.other = (self.row, self.column), self.blank()
                    else:
                        self.row, self.column = self.saved
                self.modes[value] = kind == "h"
        elif kind == "H":
            self.row = min(max(values[0], 1), self.lines) - 1
            self.column = min(max(values[1] if len(values) > 1 else 1, 1), self.columns) - 1
        elif kind == "J":
            self.cells[:] = self.blank()
            self.wrapped.clear()
        elif kind == "K":
            self.wrapped.discard(self.row)
            self.cells[self.row][0 if values[0] == 2 else self.column:] = [" "] * (self.columns - (0 if values[0] == 2 else self.column))


class Play:
    """Fork the tool on a terminal, press keys, and look at the window."""

    def __init__(self, world, *argv, size=(34, 90), env=None, before=None):
        self.screen = Screen(*size)
        self.pid, self.fd = pty.fork()
        if self.pid == 0:  # pragma: no cover - the child
            fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", *size, 0, 0))
            os.environ.update({"TERM": "xterm", **(env or {})})
            # The parent keeps its own stand-in for the server, so hand the result back as a file.
            sys.stdin, sys.stdout, sys.stderr = open(0), open(1, "w"), open(2, "w")
            signal.signal(signal.SIGINT, signal.default_int_handler)  # a run in the background may ignore it
            code = 99
            try:
                if before:
                    before()
                code = world.main(*argv)
                sys.stdout.flush()
            except BaseException:  # noqa: BLE001
                traceback.print_exc()
                sys.stderr.flush()
            finally:
                (world.bed.parent / "after.json").write_text(json.dumps([world.owner.requests, world.owner.history]))
                os._exit(code)
        self.world, self.raw, self.pages, self.fresh, self.code = world, "", [], True, None
        (world.bed.parent / "after.json").unlink(missing_ok=True)

    def read(self, seconds):
        """Take in what comes within this time. False at the end."""
        if not select.select([self.fd], [], [], seconds)[0]:
            return None
        try:
            data = os.read(self.fd, 65536)
        except OSError:
            data = b""
        if not data:
            return False
        told = self._decoder.decode(data).replace("\r\n", "\n")
        self.raw += told
        self.screen.feed(told)
        self.pages.append(self.screen.text)
        self.fresh = True
        return True

    _decoder = codecs.getincrementaldecoder("utf-8")("replace")

    def until(self, *words, timeout=20.0, gone=()):
        """Wait until all of this is in the window, none of `gone` is, and nothing moves any more."""
        end = time.monotonic() + timeout
        while True:
            alive = self.read(0.12)
            shown = " ".join(self.screen.text.split())
            fits = all(" ".join(w.split()) in shown for w in words) and not any(w in shown for w in gone)
            if self.fresh and fits and not alive:
                return self
            if alive is False or time.monotonic() > end:
                self.kill()
                pytest.fail(f"did not see {words!r} (gone: {gone!r}) in:\n{self.screen.text}")

    def press(self, keys):
        while self.read(0):
            pass
        self.fresh = False
        os.write(self.fd, keys.encode())
        return self

    def do(self, *steps, gone=()):
        """Keys and words in turn."""
        for keys, words in zip(steps[::2], steps[1::2]):
            self.press(keys).until(*([words] if isinstance(words, str) else words), gone=gone)
        return self

    def resize(self, *size):
        while self.read(0):
            pass
        self.screen.lines, self.screen.columns = size
        self.screen.normal, self.screen.other = self.screen.blank(), self.screen.blank()
        self.fresh = False
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", *size, 0, 0))
        os.kill(self.pid, signal.SIGWINCH)
        return self

    def kill(self, number=signal.SIGKILL):
        os.kill(self.pid, number)
        return self.wait()

    def hang_up(self):
        """Close the terminal window."""
        os.close(self.fd)
        self.code = os.waitstatus_to_exitcode(os.waitpid(self.pid, 0)[1])
        self._after()
        return self.code

    def wait(self):
        end = time.monotonic() + 30
        while (alive := self.read(0.5)) is not False and time.monotonic() < end:
            pass
        if self.code is None:
            if alive is not False:
                os.kill(self.pid, signal.SIGKILL)
                os.waitpid(self.pid, 0)
                pytest.fail(f"it did not end:\n{self.screen.text}")
            self.code = os.waitstatus_to_exitcode(os.waitpid(self.pid, 0)[1])
            os.close(self.fd)
        return self.code

    def end(self):
        """The exit status, and what the server has now."""
        code = self.wait()
        self._after()
        return code

    def _after(self):
        after = self.world.bed.parent / "after.json"
        if after.exists():
            self.world.owner.requests, self.world.owner.history = json.loads(after.read_text())

    @property
    def seen(self):
        """Everything that was ever in the window, or printed under it."""
        return "\n".join(self.pages)
