"""Whose move an entry is. Derived from the stored entry and the time, and never kept.

The user's list counts only what the user can move on. A question is with agents until it is answered, and an entry that
may be out of date is with its author until it is confirmed; but neither for longer than a day, so that nothing is
forgotten there.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, NamedTuple

from . import question, text

if TYPE_CHECKING:
    from .entry import Entry

USER, AGENTS, AUTHOR, LATER = "user", "agents", "author", "later"
MOST = timedelta(hours=24)  # after this it is the user's again


class Turn(NamedTuple):
    who: str
    words: str = ""  # why it is not the user's move, or why it is again
    until: str = ""

    @property
    def yours(self) -> bool:
        return self.who == USER


def of(entry: Entry, now: datetime | None = None) -> Turn:
    now = now or text.now()
    if entry.delegated:
        return Turn(AUTHOR, "you left it to its author")
    if entry.later:
        return Turn(LATER, f"back on {text.day(text.parse_time(entry.later))}", entry.later)
    asked = entry.open_question
    if asked:
        until, state = text.parse_time(asked["at"]) + MOST, question.status(entry, now)
        if state and state.state != question.NO_ANSWER and now < until:
            return Turn(AGENTS, f"you asked: {state.words}", text.stamp(until))
        return Turn(USER, "no answer")
    doubt = entry.doubt
    if doubt and not doubt.get("seen") and not (entry.started or entry.begun or entry.at_step or entry.kept):
        until = text.parse_time(doubt["at"]) + MOST
        if now < until:
            return Turn(AGENTS, f"its author has until {question.clock(text.stamp(until), now)} to say that it is still needed: "
                                f"{doubt['reason']}", text.stamp(until))
        return Turn(USER, "not confirmed")
    return Turn(USER)
