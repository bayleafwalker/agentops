"""Who has the user's question, or why it waits. Derived from the stored entry alone.

The record is one object in the `ask` step of the request. A newer question makes it void, and so does time:
a record that nobody renewed says that nobody is listening. So no sign of life has to be sent anywhere.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, NamedTuple

from . import text

if TYPE_CHECKING:
    from .entry import Entry

WITH, WAITS, NO_ANSWER = "with", "waits", "no-answer"
LAPSES = timedelta(minutes=10)  # a question that was picked up is free again after this
QUIET = timedelta(minutes=3)  # a new question that nobody noted for so long: nobody is there
LATE = timedelta(minutes=1)  # so much later than it said may a wait end


class Status(NamedTuple):
    state: str  # received, with, waits, nobody, answered, no-answer
    words: str
    who: str = ""
    since: str = ""
    until: str = ""
    why: str = ""

    @property
    def free(self) -> bool:
        """Whether an agent may pick it up."""
        return self.state in ("received", "waits", "nobody")


def read(value: Any) -> dict[str, Any] | None:
    """The stored record, or None. Anything odd is left out: it must not hide the entry."""
    try:
        if value["state"] not in (WITH, WAITS, NO_ANSWER) or type(value["to"]) is not int or type(value["tries"]) is not int:
            return None
        return {"to": value["to"], "state": value["state"], "tries": value["tries"],
                **{name: text.clean(value[name])[:most] for name, most in (("who", 40), ("why", 300), ("mark", 80))},
                **{name: text.stamp(text.parse_time(value[name])) for name in ("since", "until")}}
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


def record(entry: Entry) -> dict[str, Any] | None:
    """The record, if it is about the question that is open now."""
    asked, last = entry.asked, entry.open_question
    return asked if asked and last and asked["to"] == last["revision"] else None


def clock(stamp: str, now: datetime) -> str:
    at, today = text.parse_time(stamp).astimezone(), now.astimezone()
    return f"{at:%H:%M}" if at.date() == today.date() else f"{at:%d %b %H:%M}"


def status(entry: Entry, now: datetime | None = None) -> Status | None:
    now = now or text.now()
    if not entry.questions:
        return None
    last = entry.open_question
    if last is None:
        return Status("answered", "answered")
    kept = record(entry)
    if kept is None:
        alone = now - text.parse_time(last["at"]) > QUIET
        return Status("nobody", "nobody is listening") if alone else Status("received", "received")
    who, since, until, why = kept["who"], kept["since"], kept["until"], kept["why"]
    if kept["state"] == NO_ANSWER:
        return Status(NO_ANSWER, "no answer found" + (f": {why}" if why else ""), who, since, "", why)
    if now > text.parse_time(until) + (LATE if kept["state"] == WAITS else timedelta()):
        return Status("nobody", "nobody is listening", since=since)
    if kept["state"] == WITH:
        return Status(WITH, f"with {who} since {clock(since, now)}", who, since, until)
    return Status(WAITS, f"waits until {clock(until, now)}" + (f", {why}" if why else ""), "", since, until, why)
