"""An entry of the kind "session": something the user sits down for. It has no steps, so nothing here can "fail".

The answers are: start it, done with a short note, partly done with what is left, not now.
"""
from __future__ import annotations

import socket
from typing import TYPE_CHECKING

from . import text
from .entry import Entry
from .screen import bold, command_rows, foreign_rows

if TYPE_CHECKING:
    from .screen import App


def start(app: App, entry: Entry) -> bool:
    """Open the place that its author named, if there is one, and remember that the user began."""
    term, width = app.term, app.term.width
    folder, why = app.folder(entry)
    odd = text.odd_characters(entry.open)
    if not entry.open or folder is None or odd:
        app.current(entry)
        app.store.begin(entry)
        if entry.open:
            term.say(*command_rows(entry.open, width, "The command that opens it, NOT REVIEWED"),
                     *text.wrap("It cannot be run here, because what you see may not be what it is." if odd else
                                why + " Copy it with c on the page before.", width), "")
        term.say(*text.wrap("Started. Take your time. When you stop, open this entry again and press d if it is done, "
                            "w if a part is left.", width), "", "A good end")
        term.quote(entry.expected)
        term.pause()
        return False
    rows = [*command_rows(entry.open, width, "This opens it, NOT REVIEWED"),
            *text.wrap(f"in bash on {text.clean(socket.gethostname())} (this machine), with all your rights, in", width),
            *foreign_rows(folder, width), "", bold("[Enter] open it   [any other key] back")]
    if not app.fits(entry, rows):
        term.say("This window is too small to show the whole command. Make it larger and try again. Nothing was run.")
        term.pause()
        return False
    size = term.size
    term.say(*rows)
    if term.key(fresh=True) != "enter":
        return False
    if term.size != size:
        term.say("The window changed its size, so you may not have seen all of it. Nothing was run; try again.")
        term.pause()
        return False
    app.current(entry)
    app.store.begin(entry)
    code, _ = app.execute(entry.open, folder, "The command")  # what it printed is the user's and is not kept
    if code:
        term.say(*text.wrap("If it did not open, press a on the next page and say so. You can also copy the command.", width))
    term.say("Back at the list. On the next page: d if it is done, w if a part is left, q to go on later.")
    term.pause()
    return False


def done(app: App, entry: Entry) -> bool:
    rows = ["A good end was", *foreign_rows(entry.expected, app.term.width)]
    note = app.agree(entry, rows, "record it as done", "note")
    if note is None:
        return False
    app.store.done(entry, "Done, on the user's word." + (f"\nThe user's note: {note}" if note else ""), by_user=True,
                   facts={"how": "session", "checked": "no", **({"note": True} if note else {})})
    app.term.say("Recorded as done.")
    app.term.pause()
    return True


def partly(app: App, entry: Entry) -> bool:
    return app.partly(entry)


KEYS = {"enter": start, "d": done, "w": partly}
