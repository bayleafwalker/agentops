"""Go through the steps of an entry one screen at a time: run, copy or report, and keep the place.

What a step printed can be used by a later one. It is put into the command as text, and only
if it has nothing but plain characters, so that it cannot run as code wherever it lands.
The user sees the whole command before it runs.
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
from .store import NOTES_ROOM, follow
from .text import quote

if TYPE_CHECKING:
    from .screen import App

QUICK = 0.4  # seconds; an Enter this soon was meant for the screen before
UNSAFE = ("It has other characters than letters, digits and . _ : / @ % + = , - or starts with -. Such a value could run "
          "as code, so it is not put into a command.")
BAD_PLACE = "The command uses it in a way that cannot be filled in safely."
YOURSELF = "Press c to copy the command as it is and fill it in yourself, or x to report it."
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
        self.back = False  # one step again, after the last one

    def save(self) -> None:
        self.app.store.save_walk(self.entry, self.state)
        follow(self.entry, self.state)

    def go(self) -> bool:
        """True if the entry changed or left the list."""
        while True:
            while self.state["at"] < self.total:
                result = self.step(self.state["at"])
                self.save()
                if result in ("leave", "changed"):
                    return result == "changed"
            left = [n for n in range(1, self.total + 1) if n not in self.state["done"]]
            if not left:
                return self.finish([])
            choice = self.left_out(left)
            if choice <= 0:
                return self.finish(left) if choice == 0 else False
            self.state["at"], self.back = choice - 1, True

    def named(self, number: int) -> str:
        return f'{number} "{text.clip(" ".join(text.clean(self.entry.steps[number - 1]["say"]).split()), 60)}"'

    def left_out(self, left: list[int]) -> int:
        """Steps that were not done: go to one of them (its number), finish (0) or leave (-1)."""
        term, notice = self.term, ""
        while True:
            self.app.page(self.entry)
            term.say(*self.bar(self.total), "Not done:")
            for number in left:
                how = self.state["failed"].get(str(number))
                term.quote(self.named(number) + (f": failed, {how}" if how else ": skipped"))
            term.say("", *([bold(notice)] if notice else []),
                     bold("[number] go to that step   [Enter] finish all the same   [q] leave"))
            key = term.key(fresh=True)
            if key == "enter":
                return 0
            if key in ("q", "quit", "back"):
                return -1
            if key.isascii() and key.isdigit() and (number := self.app.number(key, max(left))) in left:
                return number
            notice = "That key does nothing here, or that step is not in the list."

    def finish(self, left: list[int]) -> bool:
        app, failed = self.app, self.state["failed"]
        app.page(self.entry)
        self.term.say(*self.bar(self.total))
        skipped = [str(n) for n in left if str(n) not in failed]
        passed = [f"{self.named(int(n))} ({how})" for n, how in sorted(failed.items(), key=lambda f: int(f[0]))]
        app.skipped = (f" Steps skipped: {', '.join(skipped)}." if skipped else "") + (
            f" Steps that failed and were passed over: {'; '.join(passed)}." if passed else "")
        app.facts = {"steps": self.total, **{name: numbers for name, numbers in (
            ("ran", self.state.get("ran", [])), ("skipped", [int(n) for n in skipped]),
            ("failed", sorted(map(int, failed)))) if numbers}}
        app.passed_over = bool(passed)
        if app.skipped:
            self.term.say("The record will say:")
            self.term.quote(app.skipped.strip())
        try:
            return app.decide(self.entry) if self.entry.kind == "decide" else app.by_hand(self.entry)
        finally:
            app.skipped, app.passed_over, app.facts = "", False, {}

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
        carried = [f"${s['gives']['name']}" for s in self.entry.steps[:at] if s.get("gives")]
        return shell.fill(command, shell.missing(command, step["say"], known=given, carried=carried), self.values)

    def why_missing(self, at: int, name: str) -> str:
        """Why typing a value would not help, or did not."""
        if not shell.fillable(self.entry.steps[at]["run"], name):
            return BAD_PLACE
        return UNSAFE if name in self.values and not shell.is_plain(self.values[name]) else ""

    def bar(self, at: int) -> list[str]:
        marks = " ".join(">" if n == at + 1 and n not in self.state["done"] else "x" if n in self.state["done"]
                         else "!" if str(n) in self.state["failed"] else "-" if n <= at else "."
                         for n in range(1, self.total + 1))
        head = f"Step {at + 1} of {self.total}" if at < self.total else f"After the last of {self.total} steps"
        return [bold(head), dim(f"{marks}   (x done, - skipped, ! failed)"), ""]

    def lines(self, at: int, command: str, missing: list[str], where: list[str]) -> list[str]:
        step, width = self.entry.steps[at], self.term.width
        running = self.state["running"]
        rows = [*map(bold, text.wrap(f"This step was started {text.ago(text.parse_time(running['at']))} and its end was not "
                                     "seen: it may still be running. Look before you run it again.", width)), ""
                ] if running and running["step"] == at + 1 else []
        rows += foreign_rows(step["say"], width)
        if command:
            rows += ["", *command_rows(command, width, "The command, NOT REVIEWED"), *where]
            for name in missing:
                rows += ["It still needs a value for", *quote(name, width)]
                why = self.why_missing(at, name)
                if why == UNSAFE:
                    rows += ["This was found, but not put in:", *quote(text.clip(self.values[name], 300), width)]
                rows += text.wrap(f"{why} {YOURSELF}", width) if why else []
        if command or step.get("expect"):
            rows += ["", "You should see"]
            rows += foreign_rows(step["expect"], width) if step.get("expect") else text.wrap(
                "Its author did not say. No error is a good sign, not a proof.", width)
        if command or step.get("if_wrong"):  # without a command there is no error to look for
            rows += ["Stop and report it if" if command else "Stop and ask if", *(
                foreign_rows(step["if_wrong"], width) if step.get("if_wrong") else text.wrap(STOP, width))]
        note = self.state.get("notes", {}).get(str(at + 1))
        rows += ["Your note", *quote(note, width)] if note else []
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
                    *(["[c] copy it"] if command and not odd else []),
                    *(["[x] something is wrong"] if command else ["[e] done, with a note", "[w] partly done", "[s] not now"])]
            more = ["n skip", *(["p step before"] if at else []), "a ask" if command else "a ask, or say what is wrong",
                    "q leave, you go on here later"]
            foot = ["", *(map(bold, text.wrap(notice, term.width)) if notice else []),
                    *map(bold, text.beside(keys, term.width, "  ")), *map(dim, text.wrap(" / ".join(more), term.width))]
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
            elif (folder and not missing and can_run and (key == "r" or key == "enter" and not copied)
                    and self.state["running"] and self.state["running"]["step"] == at + 1
                    and not term.yes("It may still be running. Run it a second time?")):
                notice = "It was not run again."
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
                if missing and not any(self.why_missing(at, name) for name in missing):
                    self.ask_value(at, missing[0])
                    notice = "Press c again to copy the command as it is now."
                else:
                    notice = term.copy(command) + (" Fill in what is missing." if missing else "") + (
                        " Press Enter when it worked.") + (
                        "" if whole else " Not all of it is on the screen: read the rest before you use it.")
                    copied = True
            elif key == "x" and command:
                if self.report(at, None, "", command):
                    return "changed"
            elif key == "e" and not command:
                others = {n: note for n, note in self.state.get("notes", {}).items() if n != str(at + 1)}
                room = NOTES_ROOM - sum(len(note) + 12 for note in others.values()) - len(self.state.get("earlier", "")) - 12
                if room < 40:
                    notice = "There is no room for another note. Ask with a instead: its author gets that at once."
                    continue
                app.page(entry)
                most = min(room, 300)
                note = app.typed(f"Your note for its author, up to {most} characters, q goes back > ", most)
                if note:
                    self.state["notes"] = {**others, str(at + 1): " ".join(note.split())}
                    self.save()
                    if self.take(at, None):
                        return self.next(at, done=True)
            elif key == "w" and not command:
                app.page(entry)
                if app.partly(entry, f"step {at + 1} of {self.total}"):
                    return "changed"
            elif key == "s" and not command:
                app.page(entry)
                if app.skip(entry):
                    return "changed"
            elif key in ("a", "x"):  # without a command, what is wrong is a question about the step
                app.page(entry)
                if app.ask(entry, at):
                    return "changed"
            else:
                notice = "That key does nothing here. The keys below do."

    def next(self, at: int, *, done: bool, failed: str = "") -> str:
        """Go on. `failed`: how the step failed that the user passes over."""
        kept = set(self.state["done"]) - {at + 1}
        self.state["done"] = sorted(kept | ({at + 1} if done else set()))
        self.state["failed"].pop(str(at + 1), None)
        if failed:
            self.state["failed"][str(at + 1)] = failed
        if self.state["running"] and self.state["running"]["step"] == at + 1:
            self.state["running"] = None
        self.state["at"], self.back = self.total if self.back else at + 1, False
        return "moved"

    def ask_value(self, at: int, name: str) -> None:
        term = self.term
        self.app.page(self.entry)
        term.say("This step needs a value for")
        term.quote(name)
        if not shell.fillable(self.entry.steps[at]["run"], name):
            term.say(BAD_PLACE, YOURSELF)
            term.pause()
            return
        source = next((n for n, s in enumerate(self.entry.steps[:at], 1)
                       if s.get("gives") and "$" + s["gives"]["name"] == name), 0)
        term.say(f"Step {source} should have printed it." if source else "No step says where it comes from.",
                 "It is put into the command, and you see the command before it runs.")
        while value := term.line("The value, q goes back > "):
            self.values[name] = value
            self.save()
            if shell.is_plain(value):
                return
            term.say(UNSAFE, "Type another one, or go back with q. " + YOURSELF)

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
        if not shell.is_plain(value):
            term.say(UNSAFE, "The later step will stop there and show it.")
        return True

    def run(self, at: int, command: str, folder: Path) -> str:
        app, term, step = self.app, self.term, self.entry.steps[at]
        app.current(self.entry)
        app.page(self.entry)
        # Written before it starts: if this terminal closes, the command may go on without it.
        self.state["running"] = {"step": at + 1, "at": text.stamp(text.now())}
        self.save()
        code, output = app.execute(command, folder, f"Step {at + 1}")
        self.state["running"] = None
        self.state["ran"] = sorted({*self.state.get("ran", []), at + 1})
        self.save()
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
            term.say("", *map(bold, text.beside([*keys, "[t] try again", "[q] leave"], term.width, "  ")))
            key = term.key(fresh=True)
            if (key == "enter" and good) or (key == "g" and not good and self.take(at, output)):
                return self.next(at, done=good, failed=failed)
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
