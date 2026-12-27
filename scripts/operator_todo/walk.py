"""Go through the steps of an entry one screen at a time: run, copy or report, and keep the place.

What a step printed can be used by a later one. Such a value is only data: it is matched
in the output, quoted, and shown inside the command before that command runs.
"""
from __future__ import annotations

import re
import socket
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import shell, text
from .entry import Entry
from .screen import bold, command_rows, dim, foreign_rows
from .text import quote

if TYPE_CHECKING:
    from .screen import App

QUICK = 0.4  # seconds; an Enter this soon was meant for the screen before
STOP = "It shows an error, or anything else than you expected. Then do not go on: press x."


def matches(wanted: str, output: str) -> bool:
    """The text itself, or a pattern that is found in the output."""
    try:
        return wanted in output or bool(re.search(wanted, output, re.M))
    except (re.error, KeyboardInterrupt):
        return False


def value_in(pattern: str, output: str) -> str:
    """The last thing in the output that fits: the pattern's first group, or all of it."""
    found = ""
    try:
        for m in re.finditer(pattern, output, re.M):
            found = (m[1] if m.re.groups else m[0]) or found
    except (re.error, KeyboardInterrupt):
        pass
    return "" if text.odd_characters(found) else found.strip()


class Walk:
    def __init__(self, app: App, entry: Entry) -> None:
        self.app, self.entry, self.term = app, entry, app.term
        self.state: dict[str, Any] = app.store.walk(entry)
        self.total = len(entry.steps)

    def save(self) -> None:
        self.app.store.save_walk(self.entry, self.state)
        self.entry.at_step = self.state["at"]

    def go(self) -> bool:
        """True if the entry changed or left the list."""
        while self.state["at"] < self.total:
            result = self.step(self.state["at"])
            self.save()
            if result in ("leave", "changed"):
                return result == "changed"
        return self.finish()

    def finish(self) -> bool:
        left = [str(n) for n in range(1, self.total + 1) if n not in self.state["done"]]
        self.app.page(self.entry)
        self.term.say(*self.bar(self.total))
        self.app.skipped = f" Steps skipped: {', '.join(left)}." if left else ""
        try:
            return self.app.decide(self.entry) if self.entry.kind == "decide" else self.app.by_hand(self.entry)
        finally:
            self.app.skipped = ""

    # One step

    @property
    def values(self) -> dict[str, str]:
        return self.state["values"]

    def command(self, at: int) -> tuple[str, list[str]]:
        """The command with the known values in it, and the names that are still missing."""
        step = self.entry.steps[at]
        command = step.get("run", "")
        # Variables that the entry gives belong to it; one of the same name in your shell does not count.
        given = {"$" + s["gives"]["name"] for s in self.entry.steps if s.get("gives")}
        missing = []
        for name in shell.missing(command, step["say"], known=given):
            filled = shell.fill(command, name, self.values[name]) if name in self.values else None
            if filled is None or text.odd_characters(filled):
                missing.append(name)
            else:
                command = filled
        return command, missing

    def bar(self, at: int) -> list[str]:
        marks = " ".join("x" if n in self.state["done"] else ">" if n == at + 1 else "-" if n <= at else "."
                         for n in range(1, self.total + 1))
        head = f"Step {at + 1} of {self.total}" if at < self.total else f"After the last of {self.total} steps"
        return [bold(head), dim(f"{marks}   (x done, - skipped)"), ""]

    def lines(self, at: int, command: str, missing: list[str], where: list[str]) -> list[str]:
        step, width = self.entry.steps[at], self.term.width
        rows = foreign_rows(step["say"], width)
        if command:
            rows += ["", *command_rows(command, width, "The command, NOT REVIEWED"), *where]
            for name in missing:
                rows += ["It still needs a value for", *quote(name, width)]
        rows += ["", "You should see"]
        rows += foreign_rows(step["expect"], width) if step.get("expect") else text.wrap(
            "Its author did not say." + (" No error is a good sign, not a proof." if command else ""), width)
        rows += ["Stop and report it if", *(foreign_rows(step["if_wrong"], width) if step.get("if_wrong")
                                            else text.wrap(STOP, width))]
        return rows

    def step(self, at: int) -> str:
        app, term, entry = self.app, self.term, self.entry
        copied, top, notice = False, 0, ""
        folder, why = app.folder(entry)
        while True:
            command, missing = self.command(at)
            odd = text.odd_characters(command)
            if odd:
                where = text.wrap("It cannot be run or copied here, because what you see may not be what it is. "
                                  "Type it yourself, or ask about it.", term.width)
            elif folder:
                where = [*text.wrap(f"in bash on {text.clean(socket.gethostname())} (this machine), "
                                    "with all your rights, in", term.width), *foreign_rows(folder, term.width)]
            else:
                where = text.wrap(why + " You can copy it.", term.width)
            can_run = bool(command) and folder is not None and not odd
            enter = ("it worked, next step" if copied else "fill in the value" if can_run and missing
                     else "run it here" if can_run else "it worked, next step" if command else "done, next step")
            keys = [f"[Enter] {enter}", *(["[r] run it here"] if can_run and copied else []),
                    *(["[c] copy it"] if command and not odd else []), "[x] something is wrong"]
            more = ["n skip", *(["p step before"] if at else []), "a ask", "q leave, you go on here later"]
            foot = ["", *(map(bold, text.wrap(notice, term.width)) if notice else []),
                    *map(bold, text.wrap("  ".join(keys), term.width)), *map(dim, text.wrap(" / ".join(more), term.width))]
            head = [*map(bold, quote(entry.title, term.width)), *self.bar(at)]
            lines = self.lines(at, command, missing, where)
            size = term.size
            top, up, down = app.draw(head, lines, foot, top)
            whole = all(n in app.on_screen for n, row in enumerate(lines) if row == command)
            drawn, notice = time.monotonic(), ""
            key = term.key(fresh=True)
            if key in ("q", "quit", "back"):
                return "leave"
            if key in ("up", "down", "page up", "page down"):
                top += {"up": -1, "down": 1, "page up": -up, "page down": down}[key]
            elif key == "enter" and time.monotonic() - drawn < QUICK:
                notice = "That was quick: read this step, then press Enter again."
            elif key in ("enter", "r") and command and term.size != size:
                notice = "The window changed its size. Read the step again, then press the key again."
            elif key == "enter" and can_run and missing and not copied:
                self.ask_value(at, missing[0])
            elif can_run and not missing and not whole and key in ("enter", "r") and (key == "r" or not copied):
                notice = ("The whole command must be on the screen before it runs. Turn the page with space, "
                          "or make the window larger.")
            elif folder and not missing and ((key == "enter" and can_run and not copied)
                                             or (key == "r" and can_run and copied)):
                result = self.run(at, command, folder)
                if result != "again":
                    return result
            elif key == "enter":
                if self.take(at, None):
                    return self.next(at, done=True)
            elif key == "n":
                return self.next(at, done=False)
            elif key == "p" and at:
                self.state["at"] = at - 1
                return "moved"
            elif key == "c" and command and not odd:
                if missing:
                    self.ask_value(at, missing[0])
                    notice = "Press c again to copy the command as it is now."
                else:
                    notice = term.copy(command) + " Press Enter when it worked." + (
                        "" if whole else " Not all of it is on the screen: read the rest before you use it.")
                    copied = True
            elif key == "x":
                if self.report(at, None, "", command):
                    return "changed"
            elif key == "a":
                app.page(entry)
                if app.ask(entry, at):
                    return "changed"
            else:
                notice = "That key does nothing here. The keys below do."

    def next(self, at: int, *, done: bool) -> str:
        kept = set(self.state["done"]) - {at + 1}
        self.state["done"] = sorted(kept | ({at + 1} if done else set()))
        self.state["at"] = at + 1
        return "moved"

    def ask_value(self, at: int, name: str) -> None:
        term = self.term
        self.app.page(self.entry)
        term.say("This step needs a value for")
        term.quote(name)
        source = next((n for n, s in enumerate(self.entry.steps[:at], 1)
                       if s.get("gives") and "$" + s["gives"]["name"] == name), 0)
        term.say(f"Step {source} should have printed it." if source else "No step says where it comes from.",
                 "It is put into the command, and you see the command before it runs.")
        while value := term.line("The value, q goes back > "):
            filled = shell.fill(self.entry.steps[at]["run"], name, value)
            if filled is not None and not text.odd_characters(value):
                self.values[name] = value
                self.save()
                return
            term.say("That value cannot be put in safely. Type another one, or go back and type the command yourself.")

    def take(self, at: int, output: str | None) -> bool:
        """Keep the value that this step gives. Without output the user types it."""
        gives = self.entry.steps[at].get("gives")
        if not gives:
            return True
        term, name = self.term, "$" + gives["name"]
        value = value_in(gives["pattern"], output) if output is not None else ""
        if not value:
            term.say("", "A later step needs a value from this one, " + (
                "but it was not found in the output:" if output is not None else "so copy it from what was printed:"))
            term.quote(name)
            typed = term.line("Paste the value, or all of the output. q goes back > ", paste=True)
            if not typed:
                return False
            value = value_in(gives["pattern"], typed) or ("" if "\n" in typed or text.odd_characters(typed) else typed)
            if not value:
                term.say("The value was not in there.")
                term.pause()
                return False
        self.values[name] = value
        self.save()
        term.say("A later step will use this value:")
        term.quote(f"{name} = {value}")
        return True

    def run(self, at: int, command: str, folder: Path) -> str:
        app, term, step = self.app, self.term, self.entry.steps[at]
        app.current(self.entry)
        app.page(self.entry)
        code, output = app.execute(command, folder, f"Step {at + 1}")
        wanted = step.get("expect_match", "")
        found = not wanted or matches(wanted, output)
        good = code == 0 and found
        if good:
            term.say(bold("It looks right." if wanted else "It ended without an error."))
        elif code == 0:
            term.say(bold("Stopped: the text that should be there is not in the output:"))
            term.quote(wanted)
        else:
            term.say(bold("Stopped: it ended with an error."))
        if step.get("expect"):
            term.say("You should see")
            term.quote(step["expect"])
        if good and not self.take(at, output):
            return "again"
        failed = "" if good else (f"exit status {code}" if code > 0 else f"stopped by signal {-code}" if code
                                  else "exit status 0, but not the expected output")
        while True:
            keys = ["[Enter] next step", "[x] something is wrong"] if good else ["[x] report it", "[g] go on anyway"]
            term.say("", *map(bold, text.wrap("  ".join([*keys, "[t] try again", "[q] leave"]), term.width)))
            key = term.key(fresh=True)
            if (key == "enter" and good) or (key == "g" and not good and self.take(at, output)):
                return self.next(at, done=True)
            if key == "t":
                return "again"
            if key in ("q", "quit", "back"):
                return "leave"
            if key == "x":
                if self.report(at, failed or f"exit status {code}, but it looks wrong", output, command):
                    return "changed"
            elif key != "g" or good:
                term.say("It did not look right, so Enter does not go on." if key == "enter"
                         else "That key does nothing here.")

    def report(self, at: int, failed: str | None, output: str, command: str) -> bool:
        """Send what went wrong with the step and its command already filled in."""
        app, term = self.app, self.term
        head = f"Step {at + 1} of {self.total} failed" + (f": {failed}" if failed else "")
        if failed is None:
            app.page(self.entry)
            term.say("What happened? Paste the output or describe it; several lines are fine.",
                     "Enter ends it, q goes back.")
            output = term.line("> ", paste=True)
            if not output:
                return False
        elif term.yes("Add a sentence of your own?"):
            remark = term.line("> ", paste=True)
            head += f"\nRemark: {remark}" if remark else ""
        head += "\n$ " + text.clip(command, 700) if command else ""
        return app.send(self.entry, head, output, "Reported. The entry stays on the list, at this step.")
