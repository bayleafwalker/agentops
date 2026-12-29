"""Acts of the user that are on their way to the server.

An act is written here before it is sent and leaves when the server has it. So it survives a server that does not
answer, and a program that ends in between. Whoever sends it later first asks whether it arrived the first time.
Text is masked, and only the user can read the file.
"""
from __future__ import annotations

import fcntl
import json
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from . import entry as entries
from . import origin, shell, text

if TYPE_CHECKING:
    from .store import Store

# The text of an act that names it in the history of an entry.
WORDS = {"done": "note", "ask": "question", "partly": "left", "drop": "reason", "later": "until", "delegate": "remark"}
_NEEDED = {"id": str, "at": str, "what": str, "args": dict, "key": str, "request_id": str, "revision": int, "title": str,
           "words": str, "leaves": bool, "typed": str, "by": list, "task": str, "undo": bool, "trouble": str}
OVER = ("changed", "not-found", "request-not-open", "revision-conflict")


def masked(value: Any) -> Any:
    return {k: shell.mask(v) if isinstance(v, str) else v for k, v in value.items()}


class Outbox:
    def __init__(self, store: Store) -> None:
        self.store = store
        self.path = store.state_dir / "outbox.json"
        self.passed: list[tuple[dict[str, Any], str, str]] = []  # what became of acts that went along with another one

    @contextmanager
    def _alone(self, name: str, wait: bool = True) -> Iterator[bool]:
        """One at a time, also between the open list and the hourly sweep."""
        try:
            self.store.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            handle = (self.store.state_dir / name).open("w")
        except OSError:  # without a place for the lock nothing can be kept either
            yield wait
            return
        with handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
            except BlockingIOError:
                yield False
                return
            yield True

    # The file

    def read(self) -> list[dict[str, Any]]:
        """What is kept, oldest first. A row that is damaged is left out."""
        try:
            rows = json.loads(self.path.read_text(encoding="utf-8"))
            return [r for r in rows if isinstance(r, dict) and r.get("what") in WORDS
                    and all(type(r.get(name)) is kind for name, kind in _NEEDED.items())]
        except (OSError, ValueError, TypeError):
            return []

    def _edit(self, change: Callable[[list[dict[str, Any]]], list[dict[str, Any]]]) -> bool:
        with self._alone("outbox.lock"):
            before = self.read()
            after = change([dict(r) for r in before])
            return before == after or self.store._save(self.path, after)

    def put(self, row: dict[str, Any]) -> bool:
        return self._edit(lambda rows: [*rows, row])

    def drop(self, *ids: str) -> bool:
        return self._edit(lambda rows: [r for r in rows if r["id"] not in ids])

    def take_back(self, row_id: str) -> bool:
        """Mark it to be undone. False if it is not kept any more, because the server has it."""
        found = []

        def change(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
            found.extend(r for r in rows if r["id"] == row_id)
            return [{**r, "undo": True} if r["id"] == row_id else r for r in rows]

        return self._edit(change) and bool(found)

    def _arrived(self, row: dict[str, Any]) -> bool:
        """The server has it, so it goes. False if the user took it back while it was sent: it stays, to be opened again."""
        self._edit(lambda rows: [r for r in rows if r["id"] != row["id"] or r["undo"] and not row["undo"]])
        return not any(r["id"] == row["id"] for r in self.read())

    def mark(self, row_id: str, **values: Any) -> bool:
        return self._edit(lambda rows: [{**r, **values} if r["id"] == row_id else r for r in rows])

    def row(self, entry: entries.Entry, what: str, args: dict[str, Any], words: str, *, leaves: bool, typed: str) -> dict[str, Any]:
        return {"id": uuid.uuid4().hex, "at": text.stamp(text.now()), "what": what, "args": masked(args), "key": entry.key,
                "request_id": entry.request_id, "revision": entry.revision, "title": entry.title, "words": shell.mask(words),
                "leaves": leaves, "typed": shell.mask(typed), "by": origin.ancestors(), "task": entries.task_digest(entry),
                "delegated": entry.delegated, "undo": False, "trouble": ""}

    # Sending

    def send(self, row: dict[str, Any], entry: entries.Entry) -> bool:
        """Send an act of the open list after those that wait already. False: it is kept, because the server does not
        answer. What the server refuses is raised, and nothing of it is kept."""
        from .store import StoreError, Unreachable
        kept = self.put(row)  # before anything can hold it up
        with self._alone("outbox.send"):
            try:
                if kept:
                    # Whoever had the lock before may have sent this one too; and those that wait go first.
                    if any(r["id"] != row["id"] for r in self._waiting()) and any(r["id"] == row["id"] for r in self._waiting()):
                        self.passed += [found for found in self._flush() if found[0]["id"] != row["id"]]
                        waits = any(r["id"] == row["id"] for r in self._waiting())
                    else:
                        waits = False
                    mine = next((r for r in self.read() if r["id"] == row["id"]), None)
                    if mine is None:
                        return True
                    if mine["trouble"]:
                        raise StoreError("changed" if mine["trouble"] == "changed" else "refused", mine["trouble"])
                    if waits:
                        return False
                with origin.recorded_from(row["by"]):
                    self.store.record(entry, lambda now: self.store.do(now, row["what"], row["args"]))
            except Unreachable:
                if not kept:
                    raise
                return False
            except Exception:
                self.drop(row["id"])
                raise
            self._arrived(row)
            return True

    def _waiting(self) -> list[dict[str, Any]]:
        return [r for r in self.read() if not r["trouble"]]

    def flush(self) -> list[tuple[dict[str, Any], str, str]]:
        """Send what is kept: rows of (act, how, why), where how is "sent", "refused", "reopened" or "dropped". It stops where
        the server stops to answer. What was refused stays, with the reason, until the user has seen it."""
        if not self._waiting():
            return []
        with self._alone("outbox.send", wait=False) as mine:
            return self._flush() if mine else []

    def _flush(self) -> list[tuple[dict[str, Any], str, str]]:
        from .store import StoreError, Unreachable
        found = []
        for row in self._waiting():
            row = next((r for r in self.read() if r["id"] == row["id"]), row)  # the user may have taken it back since
            try:
                with origin.recorded_from(row["by"]):
                    how = self._again(row)
            except Unreachable:
                break
            except Exception as exc:  # noqa: BLE001 - one odd act must not stop the others
                why = self._why_gone(row) if getattr(exc, "code", "") in OVER else text.clean(exc) or type(exc).__name__
                self.mark(row["id"], trouble=why or "changed")
                found.append((row, "refused", why))
                continue
            if not self._arrived(row):
                continue
            found.append((row, how, ""))
        return found

    def _why_gone(self, row: dict[str, Any]) -> str:
        """Why its entry is not on the list any more; "" if it only changed."""
        from .store import StoreError
        try:
            return self.store.gone(self.store.fetch(row["request_id"]))
        except StoreError:
            return ""

    def _again(self, row: dict[str, Any]) -> str:
        from .store import StoreError
        store = self.store
        now = store.fetch(row["request_id"])
        arrived = any(event["revision"] > row["revision"] and _is(event, row) for event in store._events(row["request_id"]))
        if row["undo"]:
            if arrived:
                store.reopen(now, row["what"], row["words"])
            return "reopened" if arrived else "dropped"
        if arrived:
            store.after(now, row["what"])
            return "sent"
        if now.state != "open" or now.delegated != row.get("delegated") or entries.task_digest(now) != row["task"]:
            raise StoreError("changed", "the entry changed")
        store.record(now, lambda e: store.do(e, row["what"], row["args"]))
        return "sent"


def _is(event: dict[str, Any], row: dict[str, Any]) -> bool:
    """Whether this event of the history is that act."""
    details, what = event.get("details") or {}, row["what"]
    if what == "later":
        until = str((details.get("trigger") or {}).get("until", ""))
        return event["action"] == "deferred" and bool(until) and text.parse_time(until) == text.parse_time(row["args"]["until"])
    note, by = origin.unsign(str(details.get("note") or details.get("reason") or ""))
    step = (details.get("step_id"), details.get("status"))
    fits = {"done": event["action"] == "performed-reported", "ask": step == ("ask", "blocked"), "partly": step == ("do", "blocked"),
            "drop": event["action"] == "declined" or step == ("skip", "blocked"), "delegate": step == ("skip", "in-progress")}[what]
    # A long text is cut at the server, so its beginning has to do.
    return fits and by["who"] == origin.USER and str(row["args"].get(WORDS[what]) or "")[:200].strip() in note
