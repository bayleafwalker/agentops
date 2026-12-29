"""An entry of the kind "session": something the user sits down for. It has no steps, so nothing here can "fail".

Enter opens the place that its author named. Coming back, the page asks once how far the user got.
"""
from __future__ import annotations

import socket

from . import text
from .pages import EntryView
from .screen import command_rows, foreign_rows, labelled, reach, titled


class Sitting(EntryView):
    careful = True

    def head(self) -> list[str]:
        e = self.entry
        since = f"begun {text.ago(text.parse_time(e.started))}" if e.started else "partly done" if e.left else ""
        return [*titled(e, "  ".join(filter(None, [since, "sit down", text.effort(e.minutes)])), self.width), ""]

    @property
    def can_open(self) -> bool:
        return bool(self.entry.open and self.app.folder(self.entry)[0] and not text.odd_characters(self.entry.open))

    def body(self) -> list[str]:
        e, width = self.entry, self.width
        rows = [*self.news(), *labelled("Why you", e.why, width), *labelled("Frees", reach(e), width),
                *labelled("Have ready", e.ready, width), *labelled("A good end", e.expected, width)]
        if e.open:
            folder, why = self.app.folder(e)
            rows += ["", *command_rows(e.open, width, "Enter opens it with this command, NOT REVIEWED" if self.can_open else
                                       "The command that opens it, NOT REVIEWED")]
            if self.can_open:
                rows += [f"It runs with all your rights on {text.clean(socket.gethostname())} in", *foreign_rows(folder, width)]
            else:
                rows += text.wrap("It cannot be run or copied here, because what you see may not be what it is."
                                  if text.odd_characters(e.open) else why + " You can copy it.", width)
        return [*rows, *self.notes()]

    def keys(self) -> list[tuple[str, str]]:
        begun = self.entry.started or self.entry.left
        enter = ("open it again" if begun else "open it") if self.can_open else "" if self.entry.started else "start"
        return [*([("Enter", enter)] if enter else []), ("d", "done, or how far"),
                *([("c", "copy")] if self.entry.open and not text.odd_characters(self.entry.open) else []), *self.common()]

    def why(self, key: str) -> str:
        if key == "Enter":
            return "You have started it. When you stop, d says how far you got."
        if key in ("x", "r", "n", "p"):
            return "This has no steps. d says how far you got; a asks."
        return "It has no command to copy." if key == "c" else super().why(key)

    def copy(self) -> None:
        self.as_read("c", agreed=True)
        self.message = self.app.term.copy(self.entry.open) + " When you stop, d says how far you got." + (
            f" {self.app.old_copy()}" if self.unread else "")

    def enter(self) -> str | None:
        app, entry = self.app, self.entry
        folder = app.folder(entry)[0]
        if self.can_open and not self.pager.command(entry.open):
            self.pager.top += self.pager.down
            self.message = "The whole command must be on the screen before it runs. Read on, then press Enter."
            return None
        if not self.as_read("Enter"):
            return None
        if not self.unread:  # that it began is worth no waiting
            app.store.begin(entry)
        if not self.can_open:
            self.message = "Started. Take your time. When you stop, d says how far you got."
            self.touch()
            return None
        code, _ = app.execute(entry.open, folder, "The command")  # what it printed is the user's and is not kept
        self.touch()
        ended = self.how_far()
        if ended is None and code:
            self.message = f"The command ended with exit status {code}. If it did not open, a tells its author."
        return ended

    def finished(self, note: str = "") -> str:
        return self.app.hold(self.entry, "done", "done",
                             note="Done, on the user's word." + (f"\nThe user's note: {note}" if note else ""),
                             facts={"how": "session", "checked": "no", **({"note": True} if note else {})})


