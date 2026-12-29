"""The pages after the list. Each is one frame, and a key means the same on every one of them."""
from __future__ import annotations

import socket
import time
from typing import Any

from . import settled, shell, text, turn
from .actions import ActionError, Outcome, Ready
from .entry import NO_WAY_BACK, PARTLY, Entry
from .screen import (CHANGED, App, Page, Pager, adopt, badge, bold, command_rows, dim, entry_head, entry_lines, unanswered,
                     labelled, led, left_rows, needs_person, outside_words, reach, running, titled)
from .store import QUESTION, StoreError, Unreachable
from .text import quote

# What each key does, on every page. Enter does the main thing, which the last row names.
KEYS = {
    "Enter": "the main thing: the last row says what",
    "1-9": "select, or open that entry on the list",
    "c": "copy the command",
    "r": "run the command again",
    "x": "it went wrong: tell its author",
    "a": "ask its author",
    "d": "done, or how far you got; after a copy: it worked",
    "n": "next step, without doing this one",
    "p": "the step before",
    "z": "not now: tomorrow, another day or never",
    "m": "not mine: leave it to its author",
    "u": "undo what you just did, also after it was sent, or bring an entry back",
    "i": "all details",
    "v": "show the new version, after its author changed it",
    "o": "what is with agents, for later, or left the list: not your move now",
    "/": "find an entry",
    "?": "all keys",
    "q": "back, like Esc; on the list it ends the program",
}
# The words that a page may use for a key. A test holds every page to them.
WORDS = {
    "c": {"copy", "copy again"}, "r": {"run again", "run it here", "run it all the same"}, "x": {"went wrong", "in your words"},
    "a": {"ask", "change it"},
    "d": {"done, or how far", "it worked", "it worked, next step", "it worked: done", "it worked: record the decision next"},
    "n": {"skip", "next step all the same", "finish all the same"},
    "p": {"step before"}, "z": {"not now"}, "m": {"not mine"}, "u": {"undo", "bring it back"}, "i": {"all details"}, "v": {"show the new version"},
    "o": {"with agents"}, "/": {"find"}, "?": {"keys", "more"}, "q": {"back", "quit"}}
OUT_OF_DATE = "This version is out of date, so that key does nothing here. v shows the new one."
NOT_LISTED = "This is not on the list any more, so that key does nothing here. q goes back."
OLD = {"h": "d", "s": "z"}  # still work, and name the new key
GONE = {"w": "d", "e": "d", "t": "r", "g": "n", "l": "o", "f": "", "b": ""}
ACTS = {"Enter": "enter", "c": "copy", "r": "run", "x": "wrong", "a": "ask", "d": "how_far", "n": "skip", "p": "before",
        "z": "not_now", "m": "not_mine", "i": "details", "u": "undo", "v": "new_version"}


def nothing(key: str, otherwise: str = "") -> str:
    """Why a key does nothing here."""
    if GONE.get(key) or OLD.get(key):
        new = OLD.get(key) or GONE[key]
        return f"{key} is {new} now: {KEYS[new]}."
    if key == "b":
        return "PgUp or the up key goes back a page."
    if key == "paste":
        return "A paste does nothing here."
    if key in KEYS and otherwise:
        return otherwise
    return "That key does nothing here. ? shows all keys."


def view_for(app: App, entry: Entry) -> View:
    from .sitting import Sitting
    from .walk import Steps
    if entry.kind == "session":
        return Sitting(app, entry)
    if entry.steps and not (entry.kind == "decide" and app.store.walk(entry)["at"] >= len(entry.steps)):
        return Steps(app, entry)
    if entry.kind == "decide":
        return Decision(app, entry)
    return Action(app, entry)


class View:
    """One page. `press` answers how it ended ("done", "back", "leave", "changed", "turn") or None to stay."""
    careful = False  # Enter has an effect here, so one that came too soon does not count

    def __init__(self, app: App, entry: Entry | None = None) -> None:
        self.app, self.entry, self.pager, self.message, self.since = app, entry, Pager(), "", 0.0
        self.newer: Entry | None = None  # what its author has made of it since; the page stays as it is until `v`
        self.over = ""  # why it is not on the list any more; the page stays, and nothing on it runs or records

    @property
    def width(self) -> int:
        return self.app.term.width

    def touch(self) -> None:
        """What Enter does here has just changed, or the page has. It counts from when that is drawn."""
        self.since = 0.0

    def acts(self, key: str) -> bool:
        """Whether this key runs or records something at once, so that it must not come by accident."""
        return self.careful and key in ("enter", "r")

    def by_accident(self, key: str) -> bool:
        """Whether this key acts here and was not meant for the page. An old key counts as the one it stands for."""
        key = OLD.get(key, key)
        return self.acts(key) and ACTS["Enter" if key == "enter" else key] in self.does() and not self.app.meant(self.since)

    def does(self) -> set[str]:
        return {ACTS[k] for k, _ in self.offered() if k in ACTS}

    def offered(self) -> list[tuple[str, str]]:
        """The keys that work now. Those of a version that is out of date run and record nothing."""
        if self.over:
            return [k for k in self.old_keys() if k[0] == "i"]
        return [*self.old_keys(), ("v", "show the new version")] if self.newer else [*self.keys(), *self.more()]

    def old_keys(self) -> list[tuple[str, str]]:
        """What still works when its author has changed the entry."""
        return []

    def look(self) -> None:
        """Follow what the server says about the entry while the page is open."""
        newer = self.app.newer(self.entry) if self.entry else None
        if self.entry and not newer and not self.over and (over := self.app.over.get(self.entry.request_id)):
            self.touch()
            self.over, self.pager.top = over, 0
            self.message = "Nothing was run, copied or recorded." if self.message == CHANGED else ""
        if newer is None:
            return
        self.over = ""
        if self.newer is None:
            self.touch()
            self.message = "Nothing was run, copied or recorded." if self.message == CHANGED else self.message
        self.newer = newer

    def notice(self) -> list[str]:
        """The first thing on the page of an entry that has changed or is gone."""
        if self.over and self.entry:
            typed = self.app.unsent.get(self.entry.request_id, "")
            return [*map(bold, text.wrap("This left the list while it was open. Nothing here runs or is recorded any more.", self.width)),
                    *quote(self.over, self.width), *(labelled("Your words", typed, self.width) if typed else []), ""]
        if not self.newer or not self.entry:
            return []
        what = "The steps have changed" if self.newer.steps != self.entry.steps else "Its author has changed this entry"
        kept = " Your words are kept: there, a offers them again." if self.app.unsent.get(self.newer.request_id) else ""
        kept += " What the command printed leaves the page then." if getattr(self, "result", None) else ""
        return [*map(bold, text.wrap(f"{what} since you opened this page. v shows the new version; until then nothing "
                                     f"here runs or is recorded.{kept}", self.width)), ""]

    def new_version(self) -> str:
        return "changed"

    def head(self) -> list[str]:
        return [*titled(self.entry, "", self.width), ""] if self.entry else []

    def body(self) -> list[str]:
        return []

    def keys(self) -> list[tuple[str, str]]:
        """The keys in the last rows, Enter first."""
        return []

    def more(self) -> list[tuple[str, str]]:
        """Keys that work here too, and that only ? names."""
        return []

    def show(self) -> int:
        return -1

    def page(self) -> Page:
        keys = self.offered() if self.newer or self.over else [*self.keys(), *([("?", "more")] if self.more() else [])]
        return Page([*self.head(), *self.notice()], self.body(), [*keys, ("q", "back")],
                    self.message, show=self.show())

    def press(self, key: str) -> str | None:
        if key == "back":
            return "back"
        if len(key) == 1 and key.isascii() and key.isdigit():
            if self.newer or self.over:
                self.message = NOT_LISTED if self.over else OUT_OF_DATE
                return None
            return self.digit(int(key))
        told = ""
        if key in OLD:
            told, key = nothing(key), OLD[key]
        name = "Enter" if key == "enter" else key
        offered = [k for k, _ in self.offered()]
        if name == "?":
            return self.sub(Help(self.app, {*offered, "?", "q"}))
        if name == "u" and name not in offered:
            self.app.undo()
            self.message, self.app.message = self.app.message, ""
            return None
        if name not in offered:
            self.message = NOT_LISTED if self.over and name in KEYS else OUT_OF_DATE if self.newer and name in KEYS else self.why(name)
            return None
        result = getattr(self, ACTS[name])()
        self.message = self.message or told
        return result

    def why(self, key: str) -> str:
        return nothing(key, "That does not fit here. ? shows what does.")

    def digit(self, number: int) -> str | None:
        self.message = "A number opens an entry on the list. Go back with q first."
        return None

    def sub(self, view: View) -> str | None:
        """Another page on top of this one. An outcome there ends this one too."""
        result = self.app.show(view)
        self.touch()
        return result if result in ("done", "changed", "leave", "turn") else None

    def busy(self, words: str) -> None:
        """Say what takes a moment."""
        self.message = words
        self.app.paint(self.page(), self.pager)
        self.message = ""

    def words(self, label: str, verb: str = "record it", **over: Any) -> str:
        """Text of the user, as it will be kept: without what looks like a secret."""
        found = self.app.words(self.page, label, verb, self.pager, **over)
        self.touch()
        if found and self.entry and (newer := self.app.newer(self.entry)):
            self.app.unsent[newer.request_id] = found
            raise StoreError("changed", "the entry changed")
        if found and self.entry and self.entry.request_id in self.app.over:
            self.app.unsent[self.entry.request_id] = found
            raise StoreError("changed", "the entry is not on the list any more")
        return shell.mask(found)

    def notes(self) -> list[str]:
        """What the user noted at the steps goes into whatever is recorded next."""
        told = self.app.store.notes(self.entry) if self.entry else ""
        return ["Your notes at the steps go with it:", *quote(told, self.width)] if told else []


class Help(View):
    """All keys. Those of the page before stand first."""

    def __init__(self, app: App, offered: set[str]) -> None:
        super().__init__(app)
        self.offered = offered

    def head(self) -> list[str]:
        return [bold("All keys. They mean the same everywhere."), ""]

    def body(self) -> list[str]:
        here = [k for k in KEYS if k in self.offered or k == "1-9"]
        other = [k for k in KEYS if k not in here]

        def told(key: str) -> list[str]:
            first, *rest = text.wrap(KEYS[key], self.width - 7)
            return [f"{key:<7}{first}", *(" " * 7 + row for row in rest)]

        rows = [row for k in here for row in told(k)]
        rows += ["", *map(dim, ["On other pages:", *(row for k in other for row in told(k))])] if other else []
        return [*rows, "", *text.wrap("Up and down, or k and j, move; space and PgDn turn a page, PgUp turns it back. In a text, the "
                                      "arrows, Home and End move the cursor, Ctrl-U clears it, and Esc goes back.", self.width)]


class Details(View):
    """Everything about an entry, as its author wrote it."""

    def __init__(self, app: App, entry: Entry, extra: list[str]) -> None:
        super().__init__(app, entry)
        self.extra = extra

    def head(self) -> list[str]:
        return entry_head(self.entry, self.width)

    def body(self) -> list[str]:
        name = f"Name: {self.entry.key}" + (f", {text.ago(self.entry.created)}" if self.entry.created else "")
        return [*self.extra, *text.wrap(name, self.width), "", *entry_lines(self.entry, self.width)]


class EntryView(View):
    """What the pages of an entry share: what is new about it, and the ways to leave it."""

    def __init__(self, app: App, entry: Entry) -> None:
        super().__init__(app, entry)
        self.warnings = settled.dry_check(entry)  # looks for files only
        self.verdict: settled.Verdict | None = None
        self.unread = False  # the user goes on with the copy, because the server does not answer
        self.answered = False  # an answer came after what the page shows as the last result
        app.background(lambda: app.judge(entry), self.judged)

    def judged(self, verdict: settled.Verdict | None, error: BaseException | None) -> None:
        self.verdict = verdict or settled.Verdict()
        if self.verdict.doubt:
            self.entry.doubt = {"reason": self.verdict.doubt, "at": text.stamp(text.now()), "seen": "here"}
        if self.verdict.settled:
            self.touch()

    def old_keys(self) -> list[tuple[str, str]]:
        return [("i", "all details")]

    def look(self) -> None:
        super().look()
        if self.newer or self.over:
            return
        now = next((e for e in self.app.entries if e.key == self.entry.key), None)
        if now is None or now is self.entry or (now.request_id, now.revision) == (self.entry.request_id, self.entry.revision):
            return
        if now.revision < self.entry.revision:
            return
        if len(now.answers) > len(self.entry.answers):
            self.message = "There is a new answer, at the top of this page."
            self.pager.top, self.answered = 0, True
        doubt = self.entry.doubt
        adopt(self.entry, now)
        self.entry.doubt = self.entry.doubt or doubt  # found by this page, so the server does not know it
        self.touch()  # what is under the finger may have moved

    def as_read(self, key: str, agreed: bool = False) -> bool:
        """Read it again before something runs. Without the server the user decides once, by pressing the key again."""
        self.busy("Reading the entry again...")
        try:
            self.app.current(self.entry)
            self.unread = False
        except Unreachable:
            if not self.unread and not agreed:
                self.unread = True
                self.touch()
                self.message = f"{self.app.old_copy()} {key} runs it all the same; this page does not ask again."
                return False
        return True

    def still_needed(self) -> bool:
        """Wait for the look that began when the page opened. If the entry is settled, the page says so."""
        end = time.monotonic() + 8
        while self.verdict is None and time.monotonic() < end:
            self.busy("Looking whether it is still needed...")
            time.sleep(0.05)
            self.app.tick()
        if self.verdict and self.verdict.settled:
            self.message = "It is settled already, so nothing was run. Enter takes it off the list."
            return False
        return True

    @property
    def is_settled(self) -> bool:
        return bool(self.verdict and self.verdict.settled)

    def take_off(self) -> str:
        words = self.verdict.settled
        return self.app.hold(self.entry, "settled already", "done", note=f"Already settled: {words}",
                             facts={"how": "nothing", "checked": "passed"})

    def newest(self) -> list[str]:
        """The answer to the last question. It stands above everything, also above the output it is about."""
        e = self.entry
        reply = next((a for a in e.answers if e.questions and a["to"] == e.questions[-1]["revision"]), None)
        return [*labelled("Answer", reply["answer"], self.width), ""] if reply else []

    def news(self) -> list[str]:
        """What must be read before anything else."""
        e, width, rows = self.entry, self.width, self.newest()
        if self.is_settled:
            rows += labelled("Settled already", self.verdict.settled, width)
        asked = e.questions[-1] if e.questions else None
        if asked:
            rows += led(f"You asked {text.ago(text.parse_time(asked['at']))}: ", asked["question"].split("\n")[0], width)
            if e.open_question:
                rows += map(bold, text.wrap(unanswered(e), width))
        for warning in self.warnings:
            rows += labelled("May not work", warning, width)
        if e.blanks:
            rows += text.wrap(f"Incomplete: its author left this blank: {', '.join(e.blanks)}", width)
        if e.doubt:
            rows += labelled("Look again", e.doubt["reason"], width)
        if e.again:
            rows += labelled("Back because", e.again, width)
        if e.failed:
            rows += labelled("Last try failed", e.failed["note"], width)
        if e.left:
            rows += labelled("Last time", e.left["note"].removeprefix(PARTLY), width)
        if e.adopts:
            rows += labelled("Stands for", e.adopts_title or e.adopts, width)
            rows += text.wrap("That is a request of another tool. It hears how this ends.", width)
        return [*rows, ""] if rows else []

    def reason(self) -> list[str]:
        return [*led("Why you: ", self.entry.why, self.width), *led("Frees: ", reach(self.entry), self.width)]

    def common(self) -> list[tuple[str, str]]:
        return [("a", "ask"), ("z", "not now"), ("m", "not mine"), ("i", "all details")]

    # Keys

    def details(self) -> str | None:
        return self.sub(Details(self.app, self.entry, self.extra()))

    def extra(self) -> list[str]:
        return []

    def not_now(self) -> str | None:
        return self.sub(Later(self.app, self.entry))

    def not_mine(self) -> str | None:
        return self.sub(NotMine(self.app, self.entry, self.ready()))

    def ready(self) -> Ready | None:
        return None

    def how_far(self) -> str | None:
        return self.sub(HowFar(self.app, self))

    def place(self) -> str:
        """Where in its steps the user is, for the record."""
        return ""

    def ask(self) -> str | None:
        again = "Your last question has no answer yet. Another one" if self.entry.open_question else "Your question"
        unsent = self.app.unsent.get(self.entry.request_id, "")
        if "\n" in unsent or len(unsent) > QUESTION // 2:
            return self.sub(Report(self.app, self.entry, "", unsent, "your words, not sent yet"))
        words = self.app.words(self.page, f"{again} to its author; the answer appears here", "send", self.pager, start=unsent)
        self.touch()
        if not words:
            return None
        about = f"About {self.place()}: " if self.place() else ""
        words = words if words.startswith(about) else about + words
        if self.app.store.notes(self.entry) or "\n" in words or shell.mask(words) != words or len(words) > QUESTION:
            return self.sub(Report(self.app, self.entry, "", words, "your question"))
        return self.app.hold(self.entry, "asked", "ask", question=words, leaves=False, typed=words)

    def finished(self, note: str = "") -> str | None:
        """The user says that all of it is done."""
        raise NotImplementedError

    def note_here(self) -> str:
        return "done, with a note for its author"

    def note_room(self) -> int:
        return 300


class Decision(EntryView):
    """Options, and nothing chosen before the user does."""
    careful = True

    def __init__(self, app: App, entry: Entry) -> None:
        super().__init__(app, entry)
        self.chosen = 0
        self._row = -1

    def head(self) -> list[str]:
        right = f"decide  {text.effort(self.entry.minutes)}"
        return [*titled(self.entry, right, self.width), ""]

    def body(self) -> list[str]:
        width, rows = self.width, [*self.news(), *self.reason(), ""]
        self._row = -1
        wide = min(max(text.cells(text.clean(o["label"])) + (16 if o.get("recommended") else 2) for o in self.entry.options), 34)
        for number, option in enumerate(self.entry.options, 1):
            on = number == self.chosen
            self._row = len(rows) if on else self._row
            label = text.clean(option["label"]) + ("  (recommended)" if option.get("recommended") else "")
            lead, style = f"{'>' if on else ' '} {number}  ", bold if on else str
            if width >= 70 and text.cells(label) <= wide:
                told = quote(option["outcome"], width - wide - 6)
                rows += [style(f"{lead}{label}{' ' * (wide - text.cells(label))} {told[0]}"),
                         *(" " * (wide + 6) + row for row in told[1:])]
            else:
                rows += [style(row) for row in led(lead, label, width, 5)]
                rows += ["     " + row for row in quote(option["outcome"], width - 5)]
        rows.append(f"  {len(self.entry.options) + 1}  Something else, in your own words")
        if self.entry.way_back != NO_WAY_BACK:
            rows += ["", *labelled("Way back", self.entry.way_back, width)]
        return [*rows, *(["", *n] if (n := [*self.passed(), *self.notes()]) else [])]

    def passed(self) -> list[str]:
        from .walk import passed_over
        words = passed_over(self.entry, self.app.store.walk(self.entry))[0] if self.entry.steps else ""
        return labelled("The record says", words.strip(), self.width) if words else []

    def show(self) -> int:
        return self._row

    def keys(self) -> list[tuple[str, str]]:
        if self.is_settled and not self.chosen:
            enter = "take it off the list"
        else:
            label = text.clip(text.clean(self.entry.options[self.chosen - 1]["label"]), 30) if self.chosen else ""
            enter = f'record "{label}"' if label else ""
        return [*([("Enter", enter)] if enter else []), (f"1-{len(self.entry.options) + 1}", "select"),
                *([("p", "step before")] if self.entry.steps else []), *self.common()]

    def why(self, key: str) -> str:
        if key == "Enter":
            return f"Nothing is selected. Press 1 to {len(self.entry.options) + 1} first; then Enter records it."
        if key in ("d", "c", "r", "x"):
            return f"This is a decision: 1 to {len(self.entry.options) + 1} select, Enter records."
        return super().why(key)

    def digit(self, number: int) -> str | None:
        if number <= len(self.entry.options) and number:
            self.chosen = number
        elif number == len(self.entry.options) + 1:
            words = self.words("Your own answer", most=600)
            return self.record(words, 0) if words else None
        else:
            self.message = f"There is no option {number}."
        return None

    def enter(self) -> str | None:
        if not self.chosen:
            return self.take_off()
        return self.record(text.clean(self.entry.options[self.chosen - 1]["label"]), self.chosen)

    def record(self, answer: str, number: int) -> str:
        from .walk import passed_over
        words, facts = passed_over(self.entry, self.app.store.walk(self.entry)) if self.entry.steps else ("", {})

        return self.app.hold(self.entry, f'decided "{text.clip(answer, 40)}"', "done",
                             note=f"Decision: {answer}" + (f"\n{words.strip()}" if words else ""),
                             facts={"how": "decision", "option": number, **facts})

    def before(self) -> str:
        state = self.app.store.walk(self.entry)
        self.app.store.save_walk(self.entry, {**state, "at": len(self.entry.steps) - 1})
        return "turn"


class Action(EntryView):
    """A reviewed action: what will run is on the page, and Enter runs it."""
    careful = True

    def __init__(self, app: App, entry: Entry) -> None:
        super().__init__(app, entry)
        self.plan: Ready | None = None
        self.problem, self.result, self.sure = "", "", False
        self.reading = bool(entry.action)
        if entry.action:
            app.background(lambda: app.library.prepare(entry.action), self.prepared)

    def prepared(self, ready: Ready | None, error: BaseException | None) -> None:
        self.reading, self.plan = False, ready
        self.problem = "" if error is None else str(error) if isinstance(error, (ActionError, OSError)) else type(error).__name__
        self.touch()

    def ready(self) -> Ready | None:
        return self.plan

    @property
    def runs(self) -> bool:
        return bool(self.plan and self.plan.action.run)

    def head(self) -> list[str]:
        mark = badge(self.entry)
        return [*titled(self.entry, "  ".join(filter(None, [mark, text.effort(self.entry.minutes)])), self.width), ""]

    def body(self) -> list[str]:
        e, width = self.entry, self.width
        rows = self.newest() if self.result and self.answered else []
        rows += labelled("It did not work", self.result, width) + [""] if self.result else []
        rows += [] if self.result else self.news()
        rows += [bold(running(e).capitalize() + "."), ""] if e.started else []
        rows += [*self.reason(), ""]
        if self.plan:
            rows += labelled("What it does", self.plan.what(), width)
            if self.runs:
                rows += command_rows(self.plan.shown("run"), width, "Reviewed command")
                rows += led(f"runs on {text.clean(socket.gethostname())} in a fresh copy of: ", self.plan.repo, width)
                rows += labelled("from", f"{self.plan.url}, main at {self.plan.commit[:10]}", width, whole=False)
            if self.plan.action.needs_key:
                rows.append(bold("Have your security key ready: touch it when it blinks."))
            if self.plan.action.needs_terminal:
                rows.append("It may ask you something while it runs.")
        elif e.action:
            rows += led("Its reviewed action: ", f"{e.action['id']} of {e.action['repo']}", width)
            rows += labelled("Cannot run now", self.problem, width) if self.problem else ["Reading what it does..."] if self.reading else []
        rows += [""] + labelled("You should see", e.expected, width)
        rows += labelled("Way back", self.plan.action.way_back if self.plan else e.way_back, width)
        return [*rows, *self.notes()]

    def keys(self) -> list[tuple[str, str]]:
        if self.result:
            return [("Enter", "tell its author"), ("r", "run again"), ("a", "ask"), ("i", "all details")]
        first = ("take it off the list" if self.is_settled else "run it a second time" if self.runs and self.sure else
                 "run" if self.runs else "read it again" if self.problem else "I did it" if self.plan or not self.entry.action else "")
        return [*([("Enter", first)] if first else []), *([("r", "run it all the same")] if self.is_settled and self.runs else []),
                ("d", "done, or how far"), *self.common()]

    def old_keys(self) -> list[tuple[str, str]]:
        return [*([("Enter", "tell its author")] if self.result else []), *super().old_keys()]

    def why(self, key: str) -> str:
        if key == "Enter":
            return "Still reading what it does. A moment."
        return "It runs from here only, so there is nothing to copy." if key == "c" else super().why(key)

    def enter(self) -> str | None:
        if self.result:
            return self.sub(Report(self.app, self.entry, self.result, "", "the action went wrong"))
        if self.is_settled:
            return self.take_off()
        if self.runs:
            return self.go() if self.still_needed() else None
        if self.problem:
            self.busy("Reading what it does...")
            try:
                self.plan, self.problem = self.app.library.prepare(self.entry.action or {}, fresh=True), ""
            except (ActionError, OSError) as exc:
                self.problem = str(exc)
                self.message = "It still cannot be read. You can do it by hand (d), or ask (a)."
            return None
        return self.finished()

    def run(self) -> str | None:
        self.result = ""
        return self.go()

    def go(self) -> str | None:
        app, entry, plan = self.app, self.entry, self.plan
        if not self.pager.command(plan.shown("run")):
            self.pager.top += self.pager.down
            self.message = "The whole command must be on the screen before it runs. Read on, then press Enter."
            return None
        self.busy("Checking that it is still needed...")
        app.current(entry)
        if entry.started and not self.sure:
            self.sure = True
            self.message = "It was started before and may still be running. Enter runs it a second time."
            self.touch()
            return None
        self.sure = False
        try:
            fresh = app.library.prepare(entry.action or {}, fresh=True)
        except (ActionError, OSError) as exc:
            self.problem, self.plan = str(exc), None
            self.message = "This cannot be confirmed any more, so nothing was run."
            return None
        if (fresh.commit, fresh.url) != (plan.commit, plan.url):
            self.plan = fresh
            self.touch()
            self.message = "The action changed while you were reading. Nothing was run; this is the new version."
            return None
        outcome = app.check(fresh)
        if outcome.state == "done":
            note = f"Already done: {outcome.detail or 'the check passes'} ({fresh.source()})"
            return app.hold(entry, f"done already ({text.clip(text.clean(outcome.detail or 'the check passes'), 40)})",
                            "done", note=note, facts={"how": "nothing", "checked": "passed", "source": fresh.source()})
        if outcome.state == "unknown":
            self.message = text.clip(f"Nothing was run: the check gave no clear answer: {text.clean(outcome.detail)}", 300)
            return None
        if fresh.action.ready and (able := app.check(fresh, "ready")).state != "done":
            self.message = text.clip(("Nothing was run, it is not possible yet: " if able.state == "not-done" else
                                      "Nothing was run, it is not clear if it is possible now: ")
                                     + text.clean(able.detail or "something it needs is missing"), 300)
            return None
        app.store.start(entry)
        self.answered = False
        code, trouble = app.start_action(fresh)
        self.touch()
        self.pager.top = 0
        self.busy("Checking the result...")
        after = app.settle(fresh) if code == 0 else app.check(fresh)
        detail = after.detail or "the check passes"
        facts = {"how": "action", "status": code, "source": fresh.source(),
                 "checked": {"done": "passed", "not-done": "failed"}.get(after.state, "no clear answer")}
        if code == 0 and after.state == "done":
            return app.hold(entry, f"done, and checked: {text.clip(text.clean(detail), 40)}", "done",
                            note=f"Done from the list, and checked: {detail} ({fresh.source()})", facts=facts)
        what = trouble or (f"the command ended with an error (code {code})" if code else "the command ended normally")
        state = {"done": "but the check passes", "not-done": "and the check says it is not done",
                 "unknown": "and the check gave no clear answer"}[after.state]
        self.result = f"{what[0].upper()}{what[1:]}, {state}" + (f": {after.detail}" if after.detail else ".")
        try:
            app.store.failed(entry, self.result, facts)
        except StoreError as exc:
            self.message = f"It ran, but that it failed could not be recorded: {text.clean(exc)}. Look before you run it again."
        return None

    def finished(self, note: str = "") -> str | None:
        """Done by hand: its check decides, if it gives an answer."""
        proof, facts = "", {"how": "hand", "checked": "no"}
        if self.entry.action:
            self.busy("Checking the result...")
            try:
                ready = self.app.library.prepare(self.entry.action, fresh=True)
                outcome = self.app.settle(ready)
            except (ActionError, OSError) as exc:
                outcome = Outcome("unknown", str(exc))
            if outcome.state == "not-done":
                self.message = text.clip("Nothing was recorded: the check says it is not done yet. "
                                         + text.clean(outcome.detail), 300)
                return "back"
            if outcome.state == "done":
                proof = f"Done by hand, and checked: {outcome.detail or 'the check passes'} ({ready.source()})"
                facts |= {"checked": "passed", "source": ready.source()}
        proof = proof or "Done by hand, on the user's word; not checked."
        proof += f"\nThe user's note: {note}" if note else ""
        return self.app.hold(self.entry, "done, and checked" if facts["checked"] == "passed" else "done",
                             "done", note=proof, facts=facts)


class Menu(View):
    """A few numbered answers. A number acts at once; what it does can be taken back."""

    def options(self) -> list[tuple[int, str, str]]:
        raise NotImplementedError

    def choose(self, number: int) -> str | None:
        raise NotImplementedError

    def question(self) -> str:
        raise NotImplementedError

    def after(self) -> list[str]:
        return []

    def body(self) -> list[str]:
        rows = [bold(self.question()), ""]
        for number, label, told in self.options():
            rows += [f"  {number}  {label}" + (f"  {told}" if told else "")]
        return [*rows, "", *self.after(), *self.notes()]

    def keys(self) -> list[tuple[str, str]]:
        numbers = [n for n, *_ in self.options()]
        return [(f"{numbers[0]}-{numbers[-1]}", "choose")]

    def digit(self, number: int) -> str | None:
        if number not in [n for n, *_ in self.options()]:
            self.message = f"There is no {number} here."
            return None
        return self.choose(number)

    def why(self, key: str) -> str:
        return "Choose with a number. q goes back." if key == "Enter" else super().why(key)


class Later(Menu):
    DAYS = {1: ("tomorrow", "tomorrow"), 2: ("in 3 days", "3d"), 3: ("next week", "monday")}

    def question(self) -> str:
        return "Not now. When does it come back?"

    def options(self) -> list[tuple[int, str, str]]:
        return [*((n, label, "" if n == 1 else text.day(text.until(word))) for n, (label, word) in self.DAYS.items()),
                (4, "another day", "3d, 2w, friday or 2027-01-31"), (5, "never", "it leaves the list, with your reason")]

    def choose(self, number: int) -> str | None:
        app, entry = self.app, self.entry
        if number == 5:
            reason = self.words("Never. Why not? Its author sees this, and it does not come back without a new reason", "drop it",
                                most=600, paste=False)
            return app.hold(entry, "dropped", "drop", reason=reason) if reason else None
        word = self.DAYS[number][1] if number in self.DAYS else self.words(
            "Until when? 3d, 2w, friday or 2027-01-31", paste=False,
            check=lambda v: "" if text.until(v) else "That is not a day in the future that I understand.")
        when = text.until(word) if word else None
        if when is None:
            return None
        return app.hold(entry, f"not now, back on {text.day(when)}", "later", until=text.stamp(when))


class NotMine(Menu):
    """Leave it to the author, and say if it should not have been asked at all."""

    def __init__(self, app: App, entry: Entry, ready: Ready | None = None) -> None:
        super().__init__(app, entry)
        if ready is None and entry.action:
            try:
                ready = app.library.prepare(entry.action)
            except (ActionError, OSError):
                pass
        self.person = needs_person(entry, ready)

    def question(self) -> str:
        return "Not yours to decide or do. What fits?"

    def options(self) -> list[tuple[int, str, str]]:
        if self.person:
            return [(2, "find a way without me, or explain why it needs me", ""), (3, "the same, with a remark", "")]
        return [(1, "you decide", ""), (2, "you could have decided this without asking", ""), (3, "you decide, with a remark", "")]

    def after(self) -> list[str]:
        rows = text.wrap("1 is not offered: only you can do this, or it is not clear that anyone else can.",
                         self.width) if self.person else []
        return [*rows, *left_rows(self.entry, self.person, self.width), *text.wrap(
            "It leaves your list. Until its author takes it, o shows it and u there brings it back.", self.width), ""]

    def choose(self, number: int) -> str | None:
        remark = self.words("Your remark to its author", most=600) if number == 3 else ""
        if number == 3 and not remark:
            return None
        return self.app.hold(self.entry, "left to its author", "delegate", person=self.person,
                             could_have=number == 2 and not self.person, remark=remark)


class HowFar(Menu):
    """`d`, and what a sitting ends with."""

    def __init__(self, app: App, view: EntryView) -> None:
        super().__init__(app, view.entry)
        self.view = view

    def question(self) -> str:
        return "How far did you get?"

    def options(self) -> list[tuple[int, str, str]]:
        return [(1, "done, all of it", ""), (2, "a part is left", ""), (3, "go on later", ""), (4, self.view.note_here(), "")]

    def after(self) -> list[str]:
        name = "A good end" if self.entry.kind == "session" else "You should see"
        return [*labelled(name, self.entry.expected, self.width), ""]

    def choose(self, number: int) -> str | None:
        if number == 3:
            return "leave"
        if number == 2:
            left, at = self.words("What is left? Its author sees this", most=600), self.view.place()
            return self.app.hold(self.entry, "partly done", "partly", left=left + (f" (at {at})" if at else ""),
                                 facts={"at": at} if at else None, leaves=False) if left else None
        note = ""
        if number == 4:
            most = self.view.note_room()
            if most < 40:
                self.message = "There is no room for another note. Ask with a instead: its author gets that at once."
                return None
            note = " ".join(self.words(f"Your note for its author, up to {most} characters", most=most, paste=False).split())
            if not note:
                return None
        result = self.view.finished(note)
        if result == "back":  # the page says why
            return "back"
        return result or "back"


class Report(View):
    """What goes to the server, where agents can read it: shown whole, and Enter sends it."""
    careful = True

    def __init__(self, app: App, entry: Entry, head: str, output: str, what: str, *, command: str = "",
                 again: str = "", go_on: str = "", said: str = "") -> None:
        super().__init__(app, entry)
        self.first, self.output, self.what, self.command = head, output, what, command
        self.again, self.go_on, self.remark, self.said = again, go_on, "", said

    def head(self) -> list[str]:
        return [*titled(self.entry, "this will be sent", self.width), bold(text.clip(self.what[0].upper() + self.what[1:], self.width))]

    def composed(self) -> str:
        """Masked, and short enough. Of long output the end is kept, because it says most."""
        head = self.first + (f"\nRemark: {self.remark}" if self.remark else "")
        if self.newer:  # it goes to the new version, where the old step is gone
            head += "\nThis was before you changed it." + (f" The step said: {text.clip(' '.join(self.said.split()), 400)}" if self.said else "")
        head += "\n$ " + text.clip(self.command, 700) if self.command else ""
        words, output = shell.mask(head)[:1500], shell.mask(self.output)
        most = QUESTION - len(self.app.store.with_notes(self.entry, "", QUESTION))
        if len(words) > most - 250:
            words = words[:most - 256] + " [...]"
        if output:
            words += "\nOutput:\n" if words else ""
            room, start = most - len(words), 0 if words else 600
            words += output if len(output) <= room else f"{output[:start]}\n[...]\n{output[start + 7 - room:]}"
        return self.app.store.with_notes(self.entry, words, QUESTION)

    def body(self) -> list[str]:
        words = self.composed()
        facts = "It is too long to keep whole, so its middle is left out. " if "\n[...]\n" in words else ""
        facts += "What looked like a secret is [masked]. " if shell.MASK in words else ""
        return [*quote(words, self.width), "", *text.wrap(facts + "Read it for secrets that are left. Agents can read it.", self.width)]

    def keys(self) -> list[tuple[str, str]]:
        return [("Enter", "send"), ("x", "in your words") if self.first else ("a", "change it"),
                *([("r", self.again)] if self.again else []), *([("n", self.go_on)] if self.go_on else [])]

    def old_keys(self) -> list[tuple[str, str]]:
        """What went wrong can still be told. A question about what is no longer there is kept for the new version."""
        return [("Enter", "send"), ("x", "in your words")] if self.first else []

    def look(self) -> None:
        super().look()
        if self.newer and not self.first and self.output:
            self.app.unsent[self.newer.request_id] = self.output
        if self.over and (typed := self.remark or "" if self.first else self.output):
            self.app.unsent[self.entry.request_id] = typed

    def acts(self, key: str) -> bool:
        return super().acts(key) or key == "n"  # where it came from, n may finish the entry

    def enter(self) -> str | None:
        if not self.pager.whole:
            self.pager.top += self.pager.down
            self.message = "There is more: read on. Enter sends it when you have seen all of it."
            return None
        words = self.composed()
        return self.app.hold(self.newer or self.entry, "reported" if self.first else "asked", "ask", question=words,
                             leaves=False, typed=words)

    def wrong(self) -> None:
        self.remark = self.app.words(self.page, "Your words", "add them", self.pager, start=self.remark, most=600) or self.remark
        self.touch()

    def ask(self) -> None:
        self.output = self.app.words(self.page, "Your question", "keep it", self.pager, start=self.output) or self.output
        self.touch()

    def run(self) -> str:
        return "again"

    def skip(self) -> str:
        return "go on"


class Others(View):
    """What is not the user's move now: with agents, for later, and what left the list, with or without them."""

    def __init__(self, app: App) -> None:
        super().__init__(app)
        self.chosen, self._row = 0, -1
        self.away: list[tuple[Entry, str]] | None = None
        self.trouble = ""
        self.mine: list[tuple[Entry, str]] = []
        app.background(app.store.recently_closed, self.found)

    def found(self, rows: tuple[list[tuple[Entry, str]], list[tuple[Entry, str]]] | None, error: BaseException | None) -> None:
        self.away, self.mine = rows or ([], [])
        self.trouble = "That cannot be read now." if error else ""

    def rows_of(self) -> list[tuple[str, Entry, str]]:
        later = [e for e in self.app.entries if e.later and e.request_id not in self.app.gone]
        return [*(("with", e, turn.of(e).words) for e in self.app.with_agents()),
                *(("left", e, (e.delegated or {}).get("note", "")) for e in self.app.left),
                *(("later", e, f"back on {text.day(text.parse_time(e.later))}") for e in later),
                *(("settled", e, note) for e, note in self.away or []),
                *(("mine", e, note) for e, note in self.mine)][:9]

    def head(self) -> list[str]:
        return [bold("Not your move now"), ""]

    def body(self) -> list[str]:
        width, rows, before, self._row = self.width, [], "", -1
        names = {"with": "With agents. It comes back with the answer, or after a day without one", "left": "Left to their authors, who have not taken them yet", "later": "For later",
                 "settled": "Left the list without you in the last 7 days", "mine": "Finished by you in the last 7 days"}
        for number, (part, entry, told) in enumerate(self.rows_of(), 1):
            if part != before:
                rows += ([""] if rows else []) + [names[part]]
                before = part
            on = number == self.chosen
            self._row = len(rows) if on else self._row
            rows += [bold(row) if on else row for row in led(f"{'>' if on else ' '} {number}  ", entry.title, width, 5)]
            rows += [dim("     " + row) for row in quote(told, width - 5)[:None if on else 2]]
        held = [a for a in self.app.acts if not a.sending]
        waiting = self.app.waiting()
        if waiting:
            rows += ([""] if rows else []) + ["Kept here, sent when the server answers; u on the list takes back the last one"]
            rows += [row for r in waiting for row in led("     ", f"{r['title']}: {'taken back' if r['undo'] else r['words']}", width, 5)]
        if held:
            rows += ([""] if rows else []) + ["Just done, and sent in a few seconds; u on the list takes back the last one"]
            rows += [row for a in held for row in led("     ", f"{a.entry.title}: {a.words}", width, 5)]
        if self.away is None:
            rows += ["", "Reading what left the list..."]
        elif self.trouble:
            rows += ["", self.trouble]
        elif not rows:
            rows = text.wrap("Nothing is with agents or for later, and nothing left the list in the last 7 days.", width)
        if self.app.others:
            count = len(self.app.others)
            rows += ["", f"{count} request{'' if count == 1 else 's'} from other tools, for reading only"]
            rows += [outside_words(o, width) for o in self.app.others]
        return rows

    def show(self) -> int:
        return self._row

    def on(self) -> tuple[str, Entry, str] | None:
        rows = self.rows_of()
        return rows[self.chosen - 1] if 0 < self.chosen <= len(rows) else None

    def keys(self) -> list[tuple[str, str]]:
        on, count = self.on(), len(self.rows_of())
        return [*([("Enter", "open")] if on and on[0] in ("later", "with") else []), *([("1" if count == 1 else f"1-{count}", "select")] if count else []),
                *([("u", "bring it back")] if on and on[0] not in ("later", "with") else [])]

    def why(self, key: str) -> str:
        return "Select one with its number first." if key == "Enter" and not self.on() else super().why(key)

    def digit(self, number: int) -> str | None:
        if 0 < number <= len(self.rows_of()):
            self.chosen = number
        else:
            self.message = f"There is no {number} here."
        return None

    def enter(self) -> str:
        self.app.open(self.on()[1])
        return "back"

    def undo(self) -> str | None:
        part, entry, told = self.on()
        self.busy("Bringing it back...")
        if part == "left":
            self.app.store.take_back(entry)
        elif part == "mine":
            try:
                entry = self.app.store.reopen(entry, "done", text.clip(told.split("\n")[0], 120))
            except StoreError as exc:
                if isinstance(exc, Unreachable):
                    raise
                self.message = f"It cannot be opened again: {text.clean(exc)}."
                return None
        else:
            self.app.store.bring_back(entry)
        self.app._writes += 1
        self.app.refresh(keep=True)
        self.app.chosen = entry.request_id
        self.app.message = "It is back on the list." + (" Its author may have acted on it already." if part == "mine" else "")
        return "back"
