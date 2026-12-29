"""The steps of an entry, one page for each: run, copy or report, and keep the place.

What a step printed can be used by a later one. It is put into the command as text, and only
if it has nothing but plain characters, so that it cannot run as code wherever it lands.
The user sees the whole command before it runs.
"""
from __future__ import annotations

import re
import socket
import time
from pathlib import Path
from typing import Any

from . import shell, text
from .entry import NO_WAY_BACK, Entry
from .pages import EntryView, Report
from .screen import App, badge, bold, command_rows, foreign_rows, labelled, led, titled
from .store import NOTES_ROOM, StoreError, follow
from .text import quote

UNSAFE = ("It has other characters than letters, digits and . _ : / @ % + = , - or starts with -. Such a value could run "
          "as code, so it is not put into a command.")
BAD_PLACE = "The command uses it in a way that cannot be filled in safely."
YOURSELF = "Press c to copy the command as it is and fill it in yourself, or x to report it."
STOP = "It shows an error, or anything else than you expected. Then press x."
TAIL = 5  # rows of the output on the page; all of it is on the normal screen and under i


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


def named(entry: Entry, number: int) -> str:
    return f'{number} "{text.clip(" ".join(text.clean(entry.steps[number - 1]["say"]).split()), 60)}"'


def passed_over(entry: Entry, state: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """The steps behind the user that were not done, in words for the record and as facts for programs."""
    failed = state["failed"]
    skipped = [n for n in range(1, min(state["at"], len(entry.steps)) + 1) if n not in state["done"] and str(n) not in failed]
    passed = [f"{named(entry, int(n))} ({how})" for n, how in sorted(failed.items(), key=lambda f: int(f[0]))]
    words = (f" Steps skipped: {', '.join(map(str, skipped))}." if skipped else "") + (
        f" Steps that failed and were passed over: {'; '.join(passed)}." if passed else "")
    return words, {"steps": len(entry.steps), **{name: numbers for name, numbers in (
        ("ran", state.get("ran", [])), ("skipped", skipped), ("failed", sorted(map(int, failed)))) if numbers}}


class Steps(EntryView):
    """One step at a time. After the last one comes the check that the author wrote, if it can run here."""
    careful = True

    def __init__(self, app: App, entry: Entry) -> None:
        super().__init__(app, entry)
        self.state: dict[str, Any] = app.store.walk(entry)
        self.kept = self.state.pop("kept", "")  # what stayed after a change by its author
        self.total = len(entry.steps)
        self.folder, self.no_folder = app.folder(entry)
        self.result: dict[str, Any] = {}
        self.sure = self.copied = False
        if self.state["at"] >= self.total and not self.has_check:
            self.state["at"] = self.total - 1

    def inherit(self, before: dict[str, Any]) -> None:
        """Values that kept steps printed on the page before and that are not written to disk, because they look like a secret."""
        for name, number in before.get("sources", {}).items():
            if number in self.state["done"] and name in before["values"]:
                self.values.setdefault(name, before["values"][name])
                self.state["sources"] = {**self.state.get("sources", {}), name: number}

    def giver(self, name: str) -> int:
        """The step before this one that prints this value; the last of several, or 0."""
        return max((n for n, s in enumerate(self.entry.steps[:self.at], 1) if s.get("gives") and "$" + s["gives"]["name"] == name),
                   default=0)

    # Where the user is

    @property
    def at(self) -> int:
        return self.state["at"]

    @property
    def is_check(self) -> bool:
        return self.at >= self.total

    @property
    def has_check(self) -> bool:
        given = ["$" + s["gives"]["name"] for s in self.entry.steps if s.get("gives")]
        check = self.entry.check
        return bool(check and self.folder and self.entry.kind != "decide" and not text.odd_characters(check)
                    and not shell.missing(check, carried=given))

    @property
    def last(self) -> bool:
        """Whether nothing comes after this step: the later ones may be done already."""
        return self.is_check or not self.has_check and all(n in self.state["done"] for n in range(self.at + 2, self.total + 1))

    @property
    def step(self) -> dict[str, Any]:
        if self.is_check:
            return {"say": "Check it. This command came with the entry.", "run": self.entry.check, "expect": self.entry.expected}
        return self.entry.steps[self.at]

    @property
    def values(self) -> dict[str, str]:
        return self.state["values"]

    def place(self) -> str:
        return "the check" if self.is_check else f"step {self.at + 1}"

    def save(self) -> None:
        self.app.store.save_walk(self.entry, self.state)
        follow(self.entry, self.state)

    def told(self) -> dict[str, Any]:
        """That this step was copied or run before, without word of how it went."""
        last = self.state.get("last") or {}
        return last if last.get("step") == self.at + 1 and isinstance(last.get("at"), str) else {}

    def command(self) -> tuple[str, list[str]]:
        """The command with the known values in it, and the names that are still missing."""
        command = self.step.get("run", "")
        if self.is_check:
            return command, []
        # Variables that the entry gives belong to it; one of the same name in your shell does not count.
        given = {"$" + s["gives"]["name"] for s in self.entry.steps if s.get("gives")}
        carried = [f"${s['gives']['name']}" for s in self.entry.steps[:self.at] if s.get("gives")]
        return shell.fill(command, shell.missing(command, self.step["say"], known=given, carried=carried), self.values)

    def why_missing(self, name: str) -> str:
        """Why typing a value would not help, or did not."""
        if not shell.fillable(self.step["run"], name):
            return BAD_PLACE
        return UNSAFE if name in self.values and not shell.is_plain(self.values[name]) else ""

    def mode(self) -> str:
        """What Enter does now."""
        command, missing = self.command()
        odd = bool(text.odd_characters(command))
        if self.result:
            return "worked" if self.result["good"] else "report"
        if self.is_settled:
            return "take off"
        if not command or self.at + 1 in self.state["done"]:
            return "worked"
        told = self.told()
        if told.get("how") == "copied" or odd:
            return "tell"  # nobody saw it run, so Enter must not say that it worked
        if told.get("good"):
            return "worked"
        return ("fill" if missing else "run") if self.folder else "copy"

    # The page

    def head(self) -> list[str]:
        right = ("after the steps: the check" if self.is_check else f"step {self.at + 1} of {self.total}" if self.total > 1
                 else "  ".join(filter(None, [badge(self.entry), text.effort(self.entry.minutes)])))
        return [*titled(self.entry, right, self.width), ""]

    def body(self) -> list[str]:
        e, width, step = self.entry, self.width, self.step
        command, missing = self.command()
        rows = [*map(bold, text.wrap(self.kept, width)), ""] if self.kept else []
        rows += [*(self.newest() if self.result and self.answered else []), *self.outcome()]
        if not self.result:
            rows += self.news()
            if not self.state["done"] and not self.state["failed"] and self.at == 0 or self.total == 1:
                rows += [*self.reason(), ""]
            rows += self.before_this()
        rows += foreign_rows(step["say"], width)
        if command:
            rows += self.command_part(command, missing)
        if command or step.get("expect"):
            rows += labelled("You should see", step["expect"], width) if step.get("expect") else text.wrap(
                "Its author did not say what you should see. No error is a good sign, not a proof.", width)
        if command or step.get("if_wrong"):  # without a command there is no error to look for
            rows += labelled("Stop if", step["if_wrong"], width) if step.get("if_wrong") else text.wrap(f"Stop if: {STOP}", width)
        if self.last and not self.is_check and not command:
            rows += labelled("When it worked", e.expected, width)
        if e.way_back != NO_WAY_BACK and (command or self.last):
            rows += labelled("Way back", e.way_back, width)
        note = self.state.get("notes", {}).get(str(self.at + 1))
        rows += labelled("Your note", note, width) if note and not self.last else []
        if self.last:
            words = passed_over(e, self.state)[0]
            rows += labelled("The record says", words.strip(), width) if words else []
            rows += self.notes()
        return rows

    def command_part(self, command: str, missing: list[str]) -> list[str]:
        width, rows = self.width, [""]
        if text.odd_characters(command):
            rows += command_rows(command, width, "Command, NOT REVIEWED")
            rows += text.wrap("It cannot be run or copied here, because what you see may not be what it is. "
                              "Type it yourself, or ask about it.", width)
        elif self.folder:
            rows += command_rows(command, width, "Command, NOT REVIEWED")
            rows += led(f"runs with all your rights on {text.clean(socket.gethostname())} in: ", self.folder, width)
        else:
            rows += [*command_rows(command, width, "Command, NOT REVIEWED"), *text.wrap(self.no_folder + " You can copy it.", width)]
        for name in missing:
            rows += labelled("Needs a value", name, width)
            why, giver = self.why_missing(name), self.giver(name)
            if giver in self.state["done"] and name not in self.values:
                rows += map(bold, text.wrap(f"Step {giver} has to be run again for it: its value is not known any more. p goes back "
                                            "to it, or fill the value in here.", width))
            if why == UNSAFE:
                rows += labelled("Found, not used", text.clip(self.values[name], 300), width)
            rows += text.wrap(f"{why} {YOURSELF}", width) if why else []
        return [*rows, ""]

    def before_this(self) -> list[str]:
        """What is known about this step from before."""
        running, told = self.state["running"], self.told()
        if running and running["step"] == self.at + 1:
            return [*map(bold, text.wrap(f"This step was started {text.ago(text.parse_time(running['at']))} and its end was not "
                                         "seen: it may still be running. Look before you run it again.", self.width)), ""]
        if self.at + 1 in self.state["done"]:
            return ["You have done this step.", ""]
        if not told:
            how = self.state["failed"].get(str(self.at + 1))
            return [f"You passed over this step: {text.clean(how)}.", ""] if how else []
        at = f"{text.parse_time(told['at']).astimezone():%H:%M}"
        if told["how"] == "copied":
            return [] if self.copied else [bold(f"Copied {at}. You did not say how it went."), ""]
        return [bold(f"Run {at}: it ended " + ("without an error. You did not say if it worked." if told.get("good") else
                                               f"with exit status {int(told.get('code', 1))}.")), ""]

    def outcome(self) -> list[str]:
        """How the command ended, and its last rows."""
        r, width = self.result, self.width
        if not r:
            return []
        took = f" ({r['took']:.0f} s)" if r["took"] >= 1 else ""
        if r["good"]:
            rows = [bold(("It looks right" if self.step.get("expect_match") else "It ended without an error") + took + ".")]
        else:
            rows = [bold(f"It went wrong: {r['failed']}{took}.")]
        tail = [row for row in shell.mask(r["output"]).split("\n") if row.strip()]
        rows += ["| " + text.clip(text.clean(row), width - 2) for row in tail[-TAIL:]]
        if len(tail) > TAIL:
            rows.append(f"(the last {TAIL} of {len(tail)} rows; i shows all)")
        if r.get("value"):
            rows += labelled("For a later step", r["value"], width)
        return [*rows, ""]

    def extra(self) -> list[str]:
        if not self.result.get("output"):
            return []
        return ["What it printed", *quote(shell.mask(self.result["output"]), self.width), ""]

    def keys(self) -> list[tuple[str, str]]:
        mode, (command, _) = self.mode(), self.command()
        odd, can_run = bool(text.odd_characters(command)), bool(command and self.folder and not text.odd_characters(command))
        end = "record the decision next" if self.entry.kind == "decide" else "done"
        if mode in ("worked", "tell"):
            done = self.at + 1 in self.state["done"] and not self.result
            first = "it worked" if command and not done else "done"
            enter = f"{first}: {end}" if self.last and first != end else first if self.last else "next step" if done else f"{first}, next step"
        else:
            enter = {"report": "tell its author", "take off": "take it off the list", "fill": "fill in the value",
                     "copy": "copy", "run": "run it a second time" if self.sure else "run"}[mode]
        again = "run it all the same" if mode == "take off" else "run again" if self.result or self.told().get("how") == "ran" or (
            self.at + 1 in self.state["done"]) else "run it here"
        return [("d" if mode == "tell" else "Enter", enter), *([("c", "copy again" if self.told().get("how") == "copied" else "copy")]
                                    if command and not odd and mode != "copy" else []),
                *([("x", "went wrong")] if command and mode != "report" else []),
                *([("r", again)] if can_run and mode not in ("run", "fill") else []),
                *([] if command else [("d", "done, or how far")]), ("a", "ask"), ("i", "all details")]

    def old_keys(self) -> list[tuple[str, str]]:
        tell = [("Enter", "tell its author")] if self.mode() == "report" else [("x", "went wrong")] if self.result or self.told() else []
        return [*tell, *super().old_keys()]

    def more(self) -> list[tuple[str, str]]:
        command = self.command()[0]
        can_run = bool(command and self.folder and not text.odd_characters(command))
        return [("n", "finish all the same" if self.last else "skip"),
                *([("r", "run it here")] if can_run and self.mode() in ("run", "fill") else []), *([("p", "step before")] if self.at else []),
                *([("d", "done, or how far")] if command and self.mode() != "tell" else []),
                *([("c", "copy")] if self.mode() == "copy" else []),
                *([("x", "went wrong")] if self.mode() == "report" else []), ("z", "not now"), ("m", "not mine")]

    def acts(self, key: str) -> bool:
        return super().acts(key) or key == "d" and self.mode() == "tell" or key == "n" and self.last

    def why(self, key: str) -> str:
        if key == "Enter":
            return "It did not run here, so Enter does not record it: d says it worked, x that it did not."
        if key == "c":
            return "It is not copied, because what you see may not be what it is." if self.command()[0] else "This step has no command."
        if key == "r":
            return self.no_folder if self.command()[0] else "This step has no command."
        if key == "x":
            return "This step has no command that can go wrong; a asks its author."
        return "This is the first step." if key == "p" else super().why(key)

    # Keys

    def enter(self) -> str | None:
        mode = self.mode()
        if mode == "take off":
            return self.take_off()
        if mode == "report":
            return self.report()
        if mode == "copy":
            return self.copy()
        if mode == "fill":
            return self.ask_value(self.command()[1][0])
        return self.go() if mode == "run" else self.worked()

    def how_far(self) -> str | None:
        return self.worked() if self.mode() == "tell" else super().how_far()

    def worked(self) -> str | None:
        if self.is_check:
            return self.finish(self.result["code"] if self.result else self.told().get("code"))
        if self.at + 1 not in self.state["done"] and not self.take(None):
            return None
        return self.advance(done=True)

    def skip(self) -> str | None:
        """Go on without this one."""
        if self.is_check:
            return self.finish(self.result.get("code") if self.result else None)
        return self.advance(done=False, failed=self.result.get("failed", "") if self.result else "")

    def before(self) -> None:
        self.state["at"] = self.at - 1
        self.moved()

    def moved(self) -> None:
        self.result, self.sure, self.copied, self.kept = {}, False, False, ""
        self.pager.top = 0
        self.save()
        self.touch()

    def advance(self, *, done: bool, failed: str = "") -> str | None:
        """Go on to the next step that is not done. `failed`: how the one failed that the user passes over."""
        if self.app.newer(self.entry):  # it came while the user typed
            raise StoreError("changed", "the entry changed")
        number, state = self.at + 1, {**self.state, "failed": dict(self.state["failed"])}
        state["done"] = sorted({*state["done"]} - {number} | ({number} if done else set()))
        state["failed"].pop(str(number), None)
        if failed:
            state["failed"][str(number)] = failed
        if state["running"] and state["running"]["step"] == number:
            state["running"] = None
        rest = [n for n in range(self.at + 1, self.total) if n + 1 not in state["done"]]
        if not rest and self.entry.kind != "decide" and not self.has_check:
            return self.finish(None, state)  # what is kept here stays as it is until the act is sent
        state.pop("last", None)
        state["at"] = rest[0] if rest else self.total
        self.state = state
        self.moved()
        return "turn" if not rest and self.entry.kind == "decide" else None

    def finish(self, checked: int | None, state: dict[str, Any] | None = None, note: str = "") -> str:
        state = {**(state or self.state)}
        state["at"] = max(state["at"], self.at + 1) if state["done"] or state["failed"] else state["at"]
        words, facts = passed_over(self.entry, state) if state["done"] or state["failed"] or state.get("ran") else ("", {})
        proof = "Done by hand, on the user's word; " + (
            "not checked." if checked is None else
            f"its author's check ended with {'exit status' if checked >= 0 else 'signal'} {abs(checked)}.")
        if state["failed"]:
            proof = "Closed by the user although not every step worked. " + proof
        facts = {"how": "hand", "checked": "no" if checked is None else "failed" if checked else "passed", **facts}

        def send(e: Entry) -> None:
            self.app.store.done(e, proof + words, by_user=True, facts=facts)
            self.app.store.forget_walk(e)

        return self.app.hold(self.entry, "done" + (", with steps left out" if words else ""), send)

    def finished(self, note: str = "") -> str | None:
        """From `d`: all of it is done, or with a note this step."""
        if note:
            others = {n: old for n, old in self.state.get("notes", {}).items() if n != str(self.at + 1)}
            self.state["notes"] = {**others, str(min(self.at + 1, self.total)): note}
            self.save()
            return self.finish(None) if self.is_check else self.advance(done=True) if self.take(None) else None
        state = self.state
        if state["done"] and not self.is_check:
            state = {**state, "done": sorted({*state["done"], self.at + 1})}
        return self.finish(None, state)

    def note_here(self) -> str:
        return "done, with a note for its author" if self.last else "only this step is done, with a note for its author"

    def note_room(self) -> int:
        others = {n: note for n, note in self.state.get("notes", {}).items() if n != str(self.at + 1)}
        return min(NOTES_ROOM - sum(len(note) + 12 for note in others.values()) - len(self.state.get("earlier", "")) - 12, 300)

    def copy(self) -> None:
        command, missing = self.command()
        if missing and not any(self.why_missing(name) for name in missing):
            self.ask_value(missing[0])
            self.message = self.message or "Press c again to copy the command as it is now."
            return
        self.busy("Reading the entry again...")
        self.app.current(self.entry)
        said = self.app.term.copy(command)
        self.message = said + (" Fill in what is missing." if missing else "") + " Run it, then say how it went: d it worked, x it did not." + (
            "" if self.pager.command(command) else " Not all of it was on the screen: read the rest before you use it.")
        self.state["last"] = {"step": self.at + 1, "how": "copied", "at": text.stamp(text.now())}
        self.result, self.copied = {}, True
        self.save()
        self.touch()

    def ask_value(self, name: str) -> None:
        if not shell.fillable(self.step["run"], name):
            self.message = f"{BAD_PLACE} {YOURSELF}"
            return
        source = self.giver(name)
        where = f"step {source} should have printed it" if source else "no step says where it comes from"
        found = self.app.words(self.page, f"The value for {text.clean(name)}; {where}", "put it in", self.pager, paste=False,
                               check=self.keep_odd(name))
        if found:
            self.values[name] = found
            self.state["sources"] = {k: n for k, n in self.state.get("sources", {}).items() if k != name}  # the user's own
            self.save()
        self.touch()

    def keep_odd(self, name: str) -> Any:
        """A value that is not plain is shown on the page, and not put in."""
        def check(value: str) -> str:
            if shell.is_plain(value):
                return ""
            self.values[name] = value
            self.save()
            return "It could run as code, so it is not put in. Type another one, or go back and copy the command."
        return check

    def take(self, output: str | None) -> bool:
        """Keep the value that this step gives. Without output the user pastes it."""
        gives = None if self.is_check else self.step.get("gives")
        if not gives:
            return True
        name = "$" + gives["name"]
        if output is None and self.result.get("value"):
            return True
        value = value_in(gives["pattern"], output) if output is not None else ""

        def found(typed: str) -> str:
            return value_in(gives["pattern"], typed) or ("" if "\n" in typed or text.odd_characters(typed) else typed)

        if not value and output is not None:
            return False
        if not value:
            typed = self.app.words(self.page, f"A later step needs {name}. Paste it, or all that was printed", "keep it", self.pager,
                                   check=lambda v: "" if found(v) else "The value is not in there.")
            self.touch()
            if not typed:
                return False
            value = found(typed)
        self.values[name] = value
        self.state["sources"] = {**self.state.get("sources", {}), name: self.at + 1}
        if self.result:
            self.result["value"] = f"{name} = {value}"
        self.save()
        if not shell.is_plain(value):
            self.message = "The value for a later step could run as code, so that step will show it and not use it."
        return True

    def run(self) -> str | None:
        """`r`: again, or although it was copied, done or settled already."""
        if self.is_settled:
            self.verdict.settled = ""
        return self.go(asked=True)

    def go(self, *, asked: bool = False) -> str | None:
        """Run the command that is on the page."""
        command, missing = self.command()
        if missing:
            return self.ask_value(missing[0])
        if not self.pager.command(command):
            self.pager.top += self.pager.down
            self.message = "The whole command must be on the screen before it runs. Read on, then press the key again."
            return None
        running = self.state["running"]
        if running and running["step"] == self.at + 1 and not self.sure:
            self.sure = True
            self.message = f"It may still be running. {'r' if asked and self.mode() != 'run' else 'Enter'} runs it a second time."
            self.touch()
            return None
        if not asked and not self.still_needed():
            return None
        self.busy("Reading the entry again...")
        self.app.current(self.entry)
        assert self.folder
        self.execute(command, self.folder)
        return None

    def execute(self, command: str, folder: Path) -> None:
        # Written before it starts: if this terminal closes, the command may go on without it.
        self.state["running"] = {"step": self.at + 1, "at": text.stamp(text.now())}
        self.save()
        start = time.monotonic()
        code, output = self.app.execute(command, folder, "The check" if self.is_check else f"Step {self.at + 1}")
        wanted = self.step.get("expect_match", "")
        good = code == 0 and (not wanted or matches(wanted, output))
        failed = "" if good else (f"exit status {code}" if code > 0 else f"stopped by signal {-code}" if code
                                  else "exit status 0, but not the expected output")
        self.state["running"], self.sure, self.answered = None, False, False
        self.state["last"] = {"step": self.at + 1, "how": "ran", "at": text.stamp(text.now()), "code": code, "good": good}
        if not self.is_check:
            self.state["ran"] = sorted({*self.state.get("ran", []), self.at + 1})
        self.result = {"code": code, "output": output, "good": good, "failed": failed, "took": time.monotonic() - start}
        self.save()
        self.pager.top = 0
        if good and not self.take(output):
            self.message = "A later step needs a value from this one, and it was not found in the output. Enter asks for it."
        elif code == 0 and not good:
            self.result["failed"] = f"exit status 0, but this is not in the output: {text.clip(text.clean(wanted), 60)}"
        self.touch()

    def wrong(self) -> str | None:
        """What went wrong, with the step and its command already filled in."""
        if self.result:
            return self.report(f"exit status {self.result['code']}, but it looks wrong")
        output = self.app.words(self.page, "What went wrong? Paste the output or describe it", "send", self.pager)
        self.touch()
        if not output:
            return None
        head = f"{self.named_here()} failed"
        if "\n" in output or shell.mask(output) != output or self.app.store.notes(self.entry) or len(output) > 1000 or (
                self.app.newer(self.entry)):
            return self.sub(self.reporting(head, output))
        words = self.reporting(head, output).composed()
        return self.app.hold(self.entry, "reported", lambda e: self.app.store.ask(e, words), leaves=False,
                             typed=words)

    def named_here(self) -> str:
        return "The check" if self.is_check else f"Step {self.at + 1} of {self.total}"

    def reporting(self, head: str, output: str, **over: str) -> Report:
        return Report(self.app, self.entry, head, output, f"{self.place()} went wrong", command=self.command()[0], said=self.step["say"], **over)

    def report(self, failed: str = "") -> str | None:
        head = f"{self.named_here()} failed: {failed or self.result['failed']}"
        go_on = "finish all the same" if self.last else "next step all the same"
        result = self.app.show(self.reporting(head, self.result["output"], again="run again", go_on=go_on))
        self.touch()
        if result == "again":
            return self.go(asked=True)
        if result == "go on":
            return self.skip() if not self.result["good"] else self.worked()
        return result if result in ("done", "changed") else None
