"""What agents may do with the list: see what the user sees, and read what became of the entries.

Nothing here writes, runs a command or starts a check. `view` draws with the code of the
real pages on a terminal that has no keys.
"""
from __future__ import annotations

import os
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any

from . import origin, pages, screen, text, turn
from .entry import Entry, from_snapshot
from .store import REOPENED, Store, follow

MARK = "VIEW FOR AGENTS: what the user sees at the terminal. No key works here, and nothing is run or recorded."
_LEFT = ("could_have_decided", "find_another_way", "remark")
_STATUS = re.compile(r"exit status (\d{1,3})|\(code (\d{1,3})\)")


class Paper(screen.Terminal):
    """A terminal without keys that is as wide as asked and high enough for everything."""

    def __init__(self, width: int) -> None:
        super().__init__()
        self.simple, self.colour, self.wide = True, False, width

    @property
    def size(self) -> os.terminal_size:
        return os.terminal_size((self.wide, 100_000))

    def key(self, timeout: float | None = None) -> str:
        raise RuntimeError("a view has no keys")


class Shown(screen.App):
    """The pages without anything that happens beside them."""

    def __init__(self, store: Store, width: int) -> None:
        super().__init__(store, None, Paper(width))  # type: ignore[arg-type]  # without a library no action can be read

    def background(self, work: Any, then: Any) -> None:
        pass


def _list(store: Store, width: int) -> Shown:
    app = Shown(store, width)
    app.take(store.load(), keep=False, save=False)
    app.fresh = True
    return app


def as_page(page: screen.Page) -> dict[str, Any]:
    """The rows and keys of a page, as the screen draws them."""
    return {"head": [str(row) for row in page.head if row], "rows": [str(row) for row in page.body],
            "keys": [{"key": key, "does": does} for key, does in page.keys], "message": page.message or None}


def list_model(store: Store, width: int) -> dict[str, Any]:
    app = _list(store, width)
    moves = [(e, turn.of(e)) for e in app.entries + app.left]
    return {"schema": "agentops-todo-view/v1", "page": "list", **as_page(app.list_page()),
            "entries": [{"key": e.key, "number": e.number or None, "turn": move.who, "turn_why": move.words or None,
                         "turn_until": move.until or None} for e, move in moves]}


def entry_model(store: Store, entry: Entry, width: int) -> dict[str, Any]:
    view, move = _entry(store, entry, width), turn.of(entry)
    return {"schema": "agentops-todo-view/v1", "page": "entry", "key": entry.key, **as_page(view.page()),
            "missing_keys": _missing(view), "turn": move.who, "turn_why": move.words or None, "turn_until": move.until or None}


def _entry(store: Store, entry: Entry, width: int) -> pages.View:
    follow(entry, store.walk(entry))
    return pages.view_for(Shown(store, width), entry)


def _missing(view: pages.View) -> dict[str, str]:
    """Keys that a reader may look for and that do nothing yet, and why."""
    offered = {key for key, _ in [*view.keys(), *view.more()]}
    return {key: view.why(key) for key in ("Enter", "c", "d")
            if key not in offered and not (key == "Enter" and view.entry and view.entry.action)}


def view_list(store: Store, width: int) -> None:
    app = _list(store, width)
    app.term.say(MARK)
    app.paint(app.list_page(), screen.Pager())
    if any(e.action for e in app.entries):
        app.term.say("", "Not done here: when the user opens the list, the checks of reviewed actions run, "
                         "and what is already done leaves the list.")
    app.term.say("", "One entry: agentops todo view NAME")


def view_entry(store: Store, entry: Entry, width: int) -> None:
    view = _entry(store, entry, width)
    app = view.app
    say = app.term.say
    say(MARK)
    if entry.delegated:
        say("The user left this to its author, so it is not on the user's list now. See: agentops todo results")
    elif not (move := turn.of(entry)).yours:
        say(*text.wrap(f"It is not the user's move, so it stands under o: {move.words}", width))
    page = view.page()
    app.paint(page, view.pager)
    say("")
    if entry.action:
        say("Not looked up here: what the reviewed action does. The user sees its command there, and Enter runs it.")
    for key, why in _missing(view).items():
        say(f"{key} does nothing yet: {why}")
    say("", "All details, which the user sees with i:", "", *pages.Details(app, entry, []).body())
    say("", "Not done here: when the user opens an entry, the list looks again whether it is still needed.",
        "To press the keys yourself, on a throwaway copy: agentops todo practice ENTRY.json")


# What became of the entries

WHAT = {"decided": "decided", "done": "done", "settled": "settled by a program, not by the user", "dropped": "dropped",
        "delegated": "left to you",
        "withdrawn": "withdrawn", "question": "the user asks, no answer yet", "failed": "a try failed",
        "partly": "partly done",
        "reopened": "reopened by the user, so what was recorded before does not count", "later": "put off", "doubt": "may no longer be needed",
        "incomplete": "left incomplete, only you can fill it in"}


# What its author does next.
NEXT = {
    "decided": "carry out what was chosen",
    "done": "go on with what waited for it",
    "settled": "go on with what waited for it",
    "dropped": "do without it; add it again only with a new reason (--again)",
    "question": 'agentops todo answer {key} "Do this: ..."',
    "failed": "find out why, correct the entry under the same key, or agentops todo withdraw {key} --reason TEXT",
    "partly": "do yourself what is left if you can; the rest stays with the user, so do not add it again",
    "later": "nothing until then",
    "reopened": "undo or stop what you did on the earlier outcome, and wait: the user has not decided it yet",
    "doubt": "look whether it is still needed: add it again to confirm it, or agentops todo withdraw {key} --reason TEXT",
    "incomplete": "fill in the blank fields and add it again",
}


def next_step(row: dict[str, Any]) -> str:
    if row.get("waits_for_you"):
        return f"agentops todo take {row['key']} \"what you do\""
    if row.get("waits_for_answer"):
        return f"correct the entry, or agentops todo answer {row['key']} \"Do this: ...\""
    return NEXT.get(row["what"], "").replace("{key}", row["key"])


def since(answer: str) -> datetime | None:
    """`3d`, `12h`, `2w`, a day or a full time."""
    match = re.fullmatch(r"(\d{1,4})\s*(h|d|w)", answer.strip().casefold())
    if match:
        return text.now() - timedelta(hours=int(match[1]) * {"h": 1, "d": 24, "w": 168}[match[2]])
    try:
        found = datetime.fromisoformat(answer.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return (found if found.tzinfo else found.astimezone()).astimezone(timezone.utc)


def results(store: Store, start: datetime, session: str = "") -> list[dict[str, Any]]:
    """What happened since `start`, newest first. What still stands (a question, a wait, a doubt) is always told."""
    rows: list[dict[str, Any]] = []

    def row(entry: Entry, sessions: set[str], what: str, at: str, note: str, by: dict[str, str] | None,
            **more: Any) -> None:
        said = {r["session"] for r in entry.author.values()}
        if session and session[:64] not in {s[:64] for s in sessions | said}:
            return
        rows.append({"key": entry.key, "added_by": origin.author(entry.author, sessions), "title": text.clean(entry.title), "what": what, "at": at,
                     "note": text.clean(note, multiline=True), "by": by, **more})

    def status(note: str) -> int | None:
        found = _STATUS.search(note.partition("\nOutput:\n")[0])
        return int(found[1] or found[2]) if found else None

    for entry in store.load().entries:
        sessions = {d["session_id"] for d in entry.links}
        asked = entry.open_question
        if asked:
            report = screen.FAILED_STEP.match(asked["question"])
            row(entry, sessions, "failed" if report else "question", asked["at"], asked["question"], asked["by"],
                **({"exit_status": status(asked["question"]), "step": int(report[1]), "waits_for_answer": True}
                   if report else {}))
        if entry.failed and text.parse_time(entry.failed["at"]) >= start:
            row(entry, sessions, "failed", entry.failed["at"], entry.failed["note"], entry.failed["by"],
                exit_status=status(entry.failed["note"]))
        if entry.left and text.parse_time(entry.left["at"]) >= start:
            row(entry, sessions, "partly", entry.left["at"], entry.left["note"], entry.left["by"])
        if entry.later:
            row(entry, sessions, "later", "", "", None, until=entry.later)
        if entry.again.startswith(REOPENED) and entry.created and entry.created >= start:
            row(entry, sessions, "reopened", text.stamp(entry.created), entry.again, None)
        if entry.doubt:
            row(entry, sessions, "doubt", entry.doubt["at"], entry.doubt["reason"], None)
        if entry.delegated:
            row(entry, sessions, "delegated", entry.delegated["at"], entry.delegated["note"], entry.delegated["by"],
                waits_for_you=True, **{k: entry.delegated[k] for k in _LEFT}, taken=None)
        if entry.blanks:
            row(entry, sessions, "incomplete", "", "Holds only <...>: " + ", ".join(entry.blanks), None)
    for snapshot in store.closed(start, "reported-performed", "verifying", "resolved", "declined", "withdrawn", "superseded"):
        closed = from_snapshot(snapshot)
        if closed is None:
            continue
        end = store.ending(snapshot)
        if end["kind"] == "withdrawn" and "replaced by a corrected version" in end["note"]:
            continue
        row(closed, {d["session_id"] for d in snapshot["dependants"]}, end["kind"], end["at"], end["note"], end["by"],
            **({"waits_for_you": False, **{k: end[k] for k in _LEFT}, "taken": end["taken"]} if end["kind"] == "delegated" else {}))
    for one in rows:
        one["next"] = next_step(one) or None
    return sorted(rows, key=lambda r: text.parse_time(r["at"]) if r["at"] else text.now(), reverse=True)


def needless(rows: list[dict[str, Any]]) -> dict[str, int]:
    """How often the user said `you could already decide this`, for each author."""
    return dict(Counter(row["added_by"] for row in rows if row.get("could_have_decided")).most_common())


def result_lines(rows: list[dict[str, Any]], width: int) -> list[str]:
    if not rows:
        return ["Nothing happened in that time, and no question is open."]
    lines: list[str] = []
    for row in rows:
        when = f", {text.ago(text.parse_time(row['at']))}" if row["at"] else ""
        what = WHAT[row["what"]] + (f" until {text.day(text.parse_time(row['until']))}" if row.get("until") else "")
        if row.get("could_have_decided"):
            what += "; you could have made this choice without asking"
        if "waits_for_you" in row:
            what += (f"; open until you take it: agentops todo take {row['key']} \"what you do\"" if row["waits_for_you"]
                     else "; taken")
        if row.get("exit_status") is not None:
            what += f", exit status {row['exit_status']}"
        lines += [f"{row['key']}: {what}{when}", *text.quote(row["title"], width)]
        lines += text.quote(row["note"], width) if row["note"] else []
        if row["by"]:
            lines += text.wrap(f"  recorded by {origin.words(row['by'])}", width)
        elif row["what"] == "later":
            lines += text.wrap("  who chose the day is not kept; only the user's list offers it", width)
        if row["next"] and "waits_for_you" not in row:
            lines += text.wrap(f"  next: {row['next']}", width)
        lines.append("")
    asked = needless(rows)
    if asked:
        lines += ["Asked although the choice was the author's:",
                  *(quoted for author, count in asked.items() for quoted in text.quote(f"{count} by {author}", width)), ""]
    return lines[:-1]
