"""The list and one entry on a real terminal: act, skip, ask, or say it is done."""
from __future__ import annotations

import os
import select
import shutil
import socket
import sys
import termios
import tty
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from . import actions, text
from .actions import ActionError, Library, Outcome, Ready
from .entry import Entry
from .store import Store, StoreError, Unreachable

KIND_WORDS = {"hands": "by hand", "sign": "sign", "decide": "decide", "sign-in": "sign in", "look": "look"}
_KEYS = {b"\x1b[A": "up", b"\x1b[B": "down", b"\x1bOA": "up", b"\x1bOB": "down", b"\x1b[D": "back",
         b"\x1b": "back", b"\x7f": "back", b"\r": "enter", b"\n": "enter", b"k": "up", b"j": "down"}


def agent_session() -> str:
    """Name the marker that says an agent started this process, if there is one."""
    for name in ("CLAUDECODE", "CLAUDE_CODE_CHILD_SESSION", "CODEX_THREAD_ID", "CODEX_SANDBOX", "AI_AGENT", "OPENCODE"):
        if os.environ.get(name):
            return name
    return ""


def is_terminal() -> bool:
    try:
        return sys.stdin.isatty() and sys.stdout.isatty() and os.tcgetpgrp(0) == os.getpgrp()
    except OSError:
        return False


class Terminal:
    """Whole-screen redraws and single keys; plain lines when the terminal is simple."""

    def __init__(self) -> None:
        self.simple = os.environ.get("TERM", "dumb") in ("", "dumb")
        self.colour = not self.simple and "NO_COLOR" not in os.environ

    @property
    def width(self) -> int:
        return max(min(shutil.get_terminal_size((80, 24)).columns, 100), 30)

    @property
    def height(self) -> int:
        return max(shutil.get_terminal_size((80, 24)).lines, 10)

    def style(self, value: str, code: str) -> str:
        return f"\x1b[{code}m{value}\x1b[0m" if self.colour else value

    def bold(self, value: str) -> str:
        return self.style(value, "1")

    def dim(self, value: str) -> str:
        return self.style(value, "2")

    def clear(self) -> None:
        sys.stdout.write("\n" if self.simple else "\x1b[H\x1b[2J")
        sys.stdout.flush()

    def say(self, *lines: str) -> None:
        for line in lines:
            sys.stdout.write(line + "\n")
        sys.stdout.flush()

    def key(self, *, fresh: bool = False) -> str:
        """One key. `fresh` first throws away what was typed before the question was shown."""
        fd = sys.stdin.fileno()
        before = termios.tcgetattr(fd)
        try:
            tty.setcbreak(fd, termios.TCSANOW)
            if fresh:
                termios.tcflush(fd, termios.TCIFLUSH)
            raw = os.read(fd, 1)
            if raw == b"\x1b" and select.select([fd], [], [], 0.05)[0]:
                raw += os.read(fd, 8)
        finally:
            termios.tcsetattr(fd, termios.TCSANOW, before)
        if raw in (b"", b"\x04"):
            return "quit"
        return _KEYS.get(raw, raw.decode(errors="replace") if raw[:1] != b"\x1b" else "")

    def line(self, prompt: str) -> str:
        """One typed line; empty means: changed my mind."""
        try:
            return text.clean(input(prompt)).strip()
        except (EOFError, KeyboardInterrupt):
            self.say("")
            return ""

    def yes(self, question: str) -> bool:
        self.say("", question + "  [y] yes   [any other key] no")
        return self.key(fresh=True) in ("y", "Y")

    def pause(self) -> None:
        self.say("", self.dim("Press a key to go on."))
        self.key(fresh=True)


def reach(entry: Entry) -> str:
    if len(entry.items) > 1:
        return f"{entry.waiting} ({len(entry.items)} tasks)"
    return entry.waiting


def badge(entry: Entry) -> str:
    if entry.open_question:
        return "you asked, no answer yet"
    if entry.failed:
        return "last try failed"
    if entry.questions:
        return "answered"
    if entry.stale:
        return "may be out of date"
    return ""


class App:
    def __init__(self, store: Store, library: Library, terminal: Terminal | None = None) -> None:
        self.store, self.library, self.term = store, library, terminal or Terminal()
        self.entries: list[Entry] = []
        self.others = 0
        self.news: list[str] = []
        self.show_later = False
        self.place = 0

    # The list

    def run(self) -> int:
        self.term.say("Reading the list...")
        self.refresh()
        while True:
            shown = self.visible()
            self.place = min(self.place, max(len(shown) - 1, 0))
            self.draw_list(shown)
            key = self.term.key()
            if key in ("q", "quit", "back"):
                return 0
            if key == "up":
                self.place = max(self.place - 1, 0)
            elif key == "down":
                self.place = min(self.place + 1, max(len(shown) - 1, 0))
            elif key == "l":
                self.show_later = not self.show_later
            elif key == "r":
                self.term.say("Reading the list...")
                self.refresh()
            elif shown and (key == "enter" or (key.isdecimal() and 1 <= int(key) <= len(shown))):
                self.place = self.place if key == "enter" else int(key) - 1
                self.open(shown[self.place])

    def refresh(self) -> None:
        self.news = []
        self.entries, others = self.store.load()
        self.others = len(others)
        self.close_finished()
        self.store.save_copy(self.entries)

    def visible(self) -> list[Entry]:
        ready = [e for e in self.entries if not e.later]
        return ready + ([e for e in self.entries if e.later] if self.show_later else [])

    def close_finished(self) -> None:
        """Entries whose reviewed check already passes leave the list, with the evidence."""
        candidates = [e for e in self.entries if e.action]
        if not candidates:
            return
        self.term.say("Checking what is already done...")
        with ThreadPoolExecutor(4) as pool:
            for entry, (ready, outcome) in zip(candidates, pool.map(self._quiet_check, candidates)):
                # After a failed try a passing check is not enough; the user decides then.
                if ready is None or outcome.state != "done" or entry.failed or entry.started:
                    continue
                evidence = outcome.detail or "the check passes"
                try:
                    self.store.done(entry, f"Already done, found by the check: {evidence} ({ready.source()})",
                                    by_user=False)
                except StoreError:
                    continue
                self.entries.remove(entry)
                self.news.append(f"Already done, taken off the list: {entry.title} ({evidence})")

    def _quiet_check(self, entry: Entry) -> tuple[Ready | None, Outcome]:
        try:
            ready = self.library.prepare(entry.action or {})
            if not ready.action.auto_check:
                return None, Outcome("unknown", "")
            return ready, actions.check(ready)
        except (ActionError, OSError):
            return None, Outcome("unknown", "")

    def draw_list(self, shown: list[Entry]) -> None:
        term, width = self.term, self.term.width
        later = sum(bool(e.later) for e in self.entries)
        term.clear()
        for line in list_lines(self.entries, width, shown=shown, place=self.place, term=term, height=term.height):
            term.say(line)
        for line in self.news[:4]:
            term.say(*text.wrap(line, width))
        if self.others:
            word = "request" if self.others == 1 else "requests"
            term.say(term.dim(f"{self.others} older {word} from other tools: agentops todo --others"))
        keys = ["up/down choose", "Enter open"] if shown else []
        if later:
            keys.append("l hide later" if self.show_later else f"l show {later} for later")
        term.say("", term.dim("   ".join([*keys, "r read again", "q quit"])))

    # One entry

    def open(self, entry: Entry) -> None:
        ready, problem = None, ""
        if entry.action:
            try:
                ready = self.library.prepare(entry.action)
            except (ActionError, OSError) as exc:
                problem = str(exc)
        while True:
            self.term.clear()
            self.term.say(*entry_lines(entry, self.term.width, ready=ready, problem=problem, term=self.term))
            keys = []
            if entry.kind == "decide":
                keys.append("[d] decide")
            elif ready and ready.action.run:
                keys.append("[d] do it now")
            if entry.kind != "decide":
                keys.append("[h] done by hand")
            keys += ["[s] skip", "[a] ask", "[q] back"]
            self.term.say("", self.term.bold("  ".join(keys)))
            key = self.term.key()
            if key in ("q", "quit", "back"):
                return
            step = {"d": self.do, "h": self.by_hand, "s": self.skip, "a": self.ask}.get(key)
            if step is None or (key == "h" and entry.kind == "decide") or (key == "d" and entry.kind != "decide" and not (ready and ready.action.run)):
                continue
            try:
                leave = step(entry)
            except Unreachable as exc:
                self.term.say("", f"The server did not answer ({exc}).",
                              "It may or may not have been recorded. Read the list again with r before repeating.")
                self.term.pause()
                return
            except StoreError as exc:
                changed = exc.code in ("revision-conflict", "request-not-open", "changed", "not-found")
                self.term.say("", *text.wrap("This entry changed in the meantime. Nothing was recorded; look at it again."
                                             if changed else f"It could not be recorded: {exc} ({exc.code}).",
                                             self.term.width))
                self.term.pause()
                leave = changed
            if leave:
                self.refresh()
                return

    def _current(self, entry: Entry) -> None:
        """Stop if the entry is no longer the one on the screen."""
        now = self.store.reload(entry)
        if now.revision != entry.revision or now.state != "open":
            raise StoreError("changed", "the entry changed")

    def do(self, entry: Entry) -> bool:
        if entry.kind == "decide":
            return self.decide(entry)
        say, width = self.term.say, self.term.width
        self.term.clear()  # what will run gets a page of its own
        say(self.term.bold(text.clip(text.clean(entry.title), width)), "", "Checking that it is still needed...")
        self._current(entry)
        try:
            ready = self.library.prepare(entry.action or {}, fresh=True)
        except (ActionError, OSError) as exc:
            say(*text.wrap(f"This cannot run: {exc}.", width),
                "Nothing was run. You can do it by hand, or ask with [a].")
            self.term.pause()
            return False
        outcome = actions.check(ready)
        if outcome.state == "done":
            say(*text.wrap(f"Already done: {outcome.detail or 'the check passes'}", width))
            if entry.failed and not self.term.yes("The last try failed. Take it off the list as done?"):
                return False
            self.store.done(entry, f"Already done: {outcome.detail or 'the check passes'} ({ready.source()})",
                            by_user=True)
            say("It is off the list.")
            self.term.pause()
            return True
        if outcome.state == "unknown":
            say(*text.wrap(f"The check gave no clear answer: {outcome.detail}", width),
                "Nothing was run. Try again later, or ask with [a].")
            self.term.pause()
            return False
        if ready.action.ready:
            able = actions.check(ready, "ready")
            if able.state != "done":
                say(*text.wrap(f"Not possible yet: {able.detail or 'something it needs is missing'}", width),
                    "Nothing was run.")
                self.term.pause()
                return False
        say(f"Still needed: {outcome.detail or 'the check says it is not done'}", "")
        say(*plan_lines(ready, width, self.term))
        say("", self.term.bold("[Enter] run it   [any other key] do not run"))
        if self.term.key(fresh=True) != "enter":
            say("Nothing was run.")
            self.term.pause()
            return False
        # What runs is what was shown: the same entry, and main still at the same commit.
        self._current(entry)
        try:
            same = self.library.fetch(ready.repo) == ready.commit
        except ActionError as exc:
            say("", *text.wrap(f"This cannot be confirmed any more: {exc}. Nothing was run.", width))
            self.term.pause()
            return False
        if not same:
            say("", f"{ready.repo} changed while you were reading. Nothing was run; open it again to see the new version.")
            self.term.pause()
            return True
        self.store.start(entry)
        say("", self.term.dim("-" * min(width, 60)))
        try:
            code, trouble = actions.run(ready), ""
        except ActionError as exc:
            code, trouble = -1, str(exc)
        say(self.term.dim("-" * min(width, 60)), "Checking the result...")
        after = self._settled(ready) if code == 0 else actions.check(ready)
        detail = after.detail or "the check passes"
        if code == 0 and after.state == "done":
            try:
                self.store.done(entry, f"Done from the list, and checked: {detail} ({ready.source()})", by_user=True)
            except Unreachable:
                say(self.term.bold("Done, but the server did not answer, so it is not recorded."),
                    "The entry closes by itself the next time you open the list.")
                self.term.pause()
                return True
            say(self.term.bold("Done.") + f" {detail}", *text.wrap(f"Way back: {ready.action.way_back}", width))
            self.term.pause()
            return True
        what = trouble or (f"the command ended with an error (code {code})" if code else "the command ended normally")
        state = {"done": "but the check passes", "not-done": "and the check says it is not done",
                 "unknown": "and the check gave no clear answer"}[after.state]
        note = f"{what[0].upper()}{what[1:]}, {state}" + (f": {after.detail}" if after.detail else ".")
        say(self.term.bold("It did not work.") if after.state != "done" else self.term.bold("Not clear if it worked."),
            *text.wrap(note, width), *text.wrap(f"Way back: {ready.action.way_back}", width),
            "It stays on the list. Next: read the output above, then try again or ask with [a].")
        self.store.failed(entry, note)
        self.term.pause()
        return True

    def _settled(self, ready: Ready) -> Outcome:
        """Some effects need a moment; look again until the reviewed limit."""
        import time
        end = time.monotonic() + ready.action.settle_seconds
        outcome = actions.check(ready)
        while outcome.state != "done" and time.monotonic() < end:
            time.sleep(min(3, max(end - time.monotonic(), 0)))
            outcome = actions.check(ready)
        return outcome

    def decide(self, entry: Entry) -> bool:
        self.term.say("", "Type the number of your choice, or your own answer. Empty goes back.")
        answer = self.term.line("> ")
        if not answer:
            return False
        if answer.isdecimal():
            if not 1 <= int(answer) <= len(entry.options):
                self.term.say("There is no such number.")
                self.term.pause()
                return False
            answer = text.clean(entry.options[int(answer) - 1]["label"])
        if not self.term.yes(f"Record this decision: {answer}"):
            return False
        self.store.done(entry, f"Decision: {answer}", by_user=True)
        self.term.say("Recorded. Work that waited for it can go on.")
        self.term.pause()
        return True

    def by_hand(self, entry: Entry) -> bool:
        say, width = self.term.say, self.term.width
        proof = ""
        if entry.action:
            say("", "Checking the result...")
            try:
                ready = self.library.prepare(entry.action, fresh=True)
                outcome = self._settled(ready)
            except (ActionError, OSError) as exc:
                outcome = Outcome("unknown", str(exc))
            if outcome.state == "not-done":
                say(self.term.bold("The check says it is not done yet."), *text.wrap(outcome.detail, width),
                    "Nothing was recorded.")
                self.term.pause()
                return False
            if outcome.state == "done":
                proof = f"Done by hand, and checked: {outcome.detail or 'the check passes'} ({ready.source()})"
            else:
                say(*text.wrap(f"The check gave no clear answer: {outcome.detail}", width))
        else:
            say("", "There is no automatic check for this one.",
                *text.wrap("You should now see: " + text.clean(entry.expected), width))
        if not proof:
            if not self.term.yes("Record it as done on your word?"):
                return False
            proof = "Done by hand, on the user's word; not checked."
        self.store.done(entry, proof, by_user=True)
        say("Recorded as done.")
        self.term.pause()
        return True

    def skip(self, entry: Entry) -> bool:
        self.term.say("", "Until when? For example 3d, 2w, friday or 2027-01-31. Type never to drop it.")
        answer = self.term.line("> ")
        if not answer:
            return False
        if answer.casefold() == "never":
            reason = self.term.line("Why not? (the author will see this) > ")
            if not reason:
                return False
            self.store.close_for_good(entry, reason)
            self.term.say("Dropped. It will not come back without a new reason.")
        else:
            when = text.until(answer)
            if when is None:
                self.term.say("That is not a day in the future that I understand. Nothing changed.")
                self.term.pause()
                return False
            self.store.later(entry, text.stamp(when))
            self.term.say(f"It comes back on {text.day(when)}.")
        self.term.pause()
        return True

    def ask(self, entry: Entry) -> bool:
        if entry.open_question and not self.term.yes("Your last question has no answer yet. Ask another one?"):
            return False
        self.term.say("", "What do you want to know? The answer will appear here.")
        question = self.term.line("> ")
        if not question:
            return False
        self.store.ask(entry, question[:1000])
        self.term.say("Asked. The entry stays on the list.")
        self.term.pause()
        return True


# Drawing. Agent-written text always stands behind a `|`, the tool's own words never do.

def list_lines(found: list[Entry], width: int, *, shown: list[Entry] | None = None, place: int | None = None,
               term: Terminal | None = None, height: int = 0) -> list[str]:
    bold, dim = (term.bold, term.dim) if term else (str, str)
    ready = [e for e in found if not e.later]
    shown = ready if shown is None else shown
    later = len(found) - len(ready)
    head = "Nothing waits for you." if not ready else (
        "1 thing waits for you" if len(ready) == 1 else f"{len(ready)} things wait for you")
    if ready:
        head += f", about {text.effort(sum(e.minutes for e in ready))} in all"
    head += f" ({later} for later)" if later else ""
    lines = [*(bold(line) for line in text.wrap(head, width)), ""]
    first, last = 0, len(shown)
    if height and place is not None:
        fits = max((height - 10) // 3, 1)
        first = min(max(place - fits // 2, 0), max(len(shown) - fits, 0))
        last = first + fits
    if first:
        lines.append(dim(f"  ... {first} more above"))
    for number, entry in enumerate(shown, 1):
        if not first < number <= last:
            continue
        chosen = number - 1 == place
        facts = f"{KIND_WORDS[entry.kind]}, {text.effort(entry.minutes)}"
        mark = badge(entry) if not entry.later else f"back on {text.day(text.parse_time(entry.later))}"
        if mark:
            facts = f"{mark} *  {facts}"
        lead = f"{'>' if chosen else ' '}{number:>2}  "
        if width >= 70:
            room = width - len(lead) - text.cells(facts) - 2
            title = text.clip(text.clean(entry.title), max(room, 20))
            gap = " " * max(width - len(lead) - text.cells(title) - text.cells(facts), 2)
            lines.append(lead + (bold(title) if chosen else title) + gap + dim(facts))
        else:
            title = text.clip(text.clean(entry.title), width - len(lead))
            lines += [lead + (bold(title) if chosen else title), "     " + dim(facts)]
        since = text.ago(entry.created) if entry.created else ""
        under = f"Waiting: {text.clean(reach(entry))}"
        lines += ["     " + dim(text.clip(under, width - 7 - len(since)) + (f"  {since}" if since else "")), ""]
    if last < len(shown):
        lines.append(dim(f"  ... {len(shown) - last} more below"))
    return lines


def _quoted(value: str, width: int) -> list[str]:
    return ["  | " + line for line in text.wrap(text.clean(value, multiline=True), width - 4)]


def entry_lines(entry: Entry, width: int, *, ready: Ready | None = None, problem: str = "",
                term: Terminal | None = None) -> list[str]:
    bold, dim = (term.bold, term.dim) if term else (str, str)
    lines = [bold(text.clip(text.clean(entry.title), width)),
             dim(f"{KIND_WORDS[entry.kind]}, {text.effort(entry.minutes)}"
                 + (f", since {text.ago(entry.created)}" if entry.created else "")
                 + (f", needed by {text.day(text.parse_time(entry.by + 'T12:00:00Z'))}" if entry.by else "")), ""]

    def part(name: str, *values: str) -> None:
        lines.append(name)
        for value in values:
            lines.extend(_quoted(value, width))
        lines.append("")

    if entry.again:
        part("Back on the list because", entry.again)
    part("Why", entry.why)
    part("What waits for it", reach(entry))
    for asked in entry.questions[-3:]:
        reply = next((a for a in entry.answers if a["to"] == asked["revision"]), None)
        part(f"You asked ({text.ago(text.parse_time(asked['at']))})", asked["question"])
        if reply:
            part("Answer", reply["answer"])
        else:
            lines[-1:] = ["  No answer yet.", ""]
    if entry.failed:
        part(f"The last try failed ({text.ago(text.parse_time(entry.failed['at']))})", entry.failed["note"])
    if entry.kind == "decide":
        lines.append("Your options")
        for number, option in enumerate(entry.options, 1):
            lines += _quoted(f"{number}. {option['label']}" + ("  (recommended)" if option.get("recommended") else ""), width)
            lines += _quoted("   " + option["outcome"], width)
        lines.append("")
    where = entry.where["host"] + (f", in {entry.where['directory']}" if entry.where["directory"] != "-" else "")
    if entry.steps:
        lines.append(bold("Steps for you to do") + "  NOT REVIEWED: read each command before you copy it")
        lines += _quoted(f"On {where}", width)
        for number, step in enumerate(entry.steps, 1):
            lines += _quoted(f"{number}. {step['say']}", width)
            if step.get("run"):
                # Not wrapped, so that a copied command stays whole.
                lines += ["  |    " + line for line in text.clean(step["run"], multiline=True).split("\n")]
        lines.append("")
    if ready:
        lines += [bold("Reviewed action"), *text.wrap(ready.action.effect, width, "  ")]
        lines += [] if ready.action.run else ["  You do it by hand; the check is automatic."]
        lines.append("")
    elif entry.action:
        lines += [bold("Its action cannot run now"), *text.wrap(text.clean(problem), width, "  "), ""]
    part("When it worked", entry.expected)
    part("Way back", entry.way_back)
    checked = text.parse_time(entry.precondition["checked_at"])
    lines.append(f"Checked by its author {text.ago(checked)}" + (" - may be out of date" if entry.stale else ""))
    lines += _quoted(f"{entry.precondition['check']}: {entry.precondition['result']}", width)
    if entry.check:
        lines += _quoted(f"To check afterwards: {entry.check}", width)
    return lines


def plan_lines(ready: Ready, width: int, term: Terminal) -> list[str]:
    where = {"reviewed": "a fresh copy of that commit", "home": str(ready.directory),
             "checkout": f"your checkout {ready.directory}"}[ready.action.directory]
    lines = [term.bold("This will run"), "  " + ready.shown("run"),
             f"  on     {text.clean(socket.gethostname())} (this machine), in {where}",
             f"  from   {ready.source()}", *text.wrap(f"does   {ready.action.effect}", width, "  "),
             *text.wrap(f"undo   {ready.action.way_back}", width, "  ")]
    if ready.action.needs_key:
        lines.append(term.bold("  Have your security key ready: touch it when it blinks."))
    if ready.action.needs_terminal:
        lines.append("  It may ask you something while it runs.")
    return lines


def outside_words(snapshot: dict[str, Any], width: int) -> str:
    packet = snapshot.get("packet") if isinstance(snapshot.get("packet"), dict) else {}
    created = text.ago(text.parse_time(snapshot["created_at"]))
    title = text.clean(packet.get("required_outcome", "(no title)"))
    return f"  | {text.clip(title, width - 8 - len(created))}  {created}"
