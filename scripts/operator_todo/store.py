"""The one durable list: operator requests at their owner, reached through the existing client.

Nothing is decided locally. When the server cannot be reached, the copy of the last list
is shown, and what the user does waits in the outbox.
"""
from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import subprocess
import threading
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, NamedTuple

from . import entry as entries
from . import origin, question as questions, settled, shell, text
from .entry import Entry
from .outbox import Outbox

ROOT = Path(__file__).resolve().parents[2]
LIMIT = ("This hands over the choice. It isn't approval to delete, publish, sign, spend or change access; "
         "whatever needed the user's approval before still does.")
CHOICE = "The user leaves this choice to its author. "
COULD_HAVE = "The author could have made it without asking. "
ANOTHER_WAY = "The user has not done this. Find a way without the user, or explain why it needs the user. This approves nothing."
_REMARK = "\nRemark: "
NOTES = "\nThe user's notes: "
REPLACED = "replaced by a corrected version"
WITHDRAWN = "Withdrawn by its author: "
REOPENED = "Reopened by the user. Recorded before: "
NOTES_ROOM = 780  # characters that the notes at the steps may have together
QUESTION = 1850  # characters of one question; the server keeps 2048, with the line that says who wrote it
FOUND_BY_CHECK = "Already done, found by the check of:"
Invoke = Callable[[str, dict[str, Any]], Any]


class StoreError(RuntimeError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code


class Unreachable(StoreError):
    pass


class Owner:
    """The existing `agentops operator-requests mcp` client, kept open for the session."""

    def __init__(self, repo: str, profile: str = "", timeout: float = 25) -> None:
        self.repo, self.timeout = repo, timeout
        command = [str(ROOT / "bin" / "agentops"), "operator-requests", "mcp"]
        if profile:
            command += ["--profile", profile]
        self._command = command
        self._child: subprocess.Popen[str] | None = None
        self._lines: queue.Queue[str] = queue.Queue()
        self._number = 0
        self._lock = threading.RLock()  # the list reads and records in the background
        self._over = False

    def _start(self) -> subprocess.Popen[str]:
        if self._child is None:
            child = subprocess.Popen(self._command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, text=True, start_new_session=True)

            def read() -> None:
                assert child.stdout is not None
                for line in child.stdout:
                    self._lines.put(line)
                self._lines.put("")

            threading.Thread(target=read, daemon=True).start()
            self._child = child
        return self._child

    def __call__(self, operation: str, arguments: dict[str, Any]) -> Any:
        with self._lock:
            if self._over:
                raise Unreachable("no-answer", "the list is closed")
            return self._ask(operation, arguments)

    def _ask(self, operation: str, arguments: dict[str, Any]) -> Any:
        self._number += 1
        message = {"jsonrpc": "2.0", "id": self._number, "method": "tools/call", "params": {
            "name": "operator_request_" + operation.replace("-", "_"),
            "arguments": {"repo_id": self.repo, "arguments": arguments}}}
        try:
            child = self._start()
            assert child.stdin is not None
            child.stdin.write(json.dumps(message) + "\n")
            child.stdin.flush()
            line = self._lines.get(timeout=self.timeout)
            answer = json.loads(line)
        except (OSError, queue.Empty, ValueError):
            self.close()
            raise Unreachable("no-answer", "the server did not answer") from None
        if answer.get("id") != self._number or "result" not in answer:
            self.close()
            raise Unreachable("no-answer", "the server gave an answer that does not fit")
        value = answer["result"]["structuredContent"]
        if answer["result"].get("isError"):
            code = str(value.get("code", "refused"))
            if code == "profile-required":
                raise Unreachable(code, "no server profile is set; name it as `profile` in the settings file, "
                                        "see docs/runbooks/todo.md")
            kind = Unreachable if code in ("owner-initialization-refused", "owner-transport-failed") or "unavailable" in code else StoreError
            raise kind(code, text.clean(value.get("message", "")))
        return value

    def end(self) -> None:
        """Close it for good, also under a request that still waits for its answer in the background."""
        self._over = True
        self.close()

    def close(self) -> None:
        child, self._child = self._child, None
        if child is not None:
            try:
                if child.stdin:
                    child.stdin.close()
                child.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                child.kill()
                child.wait()
        self._lines = queue.Queue()


class Loaded(NamedTuple):
    entries: list[Entry]
    others: list[dict[str, Any]]      # open requests written for other tools
    unreadable: list[dict[str, Any]]  # entries of this list that cannot be read

    @property
    def waiting(self) -> list[Entry]:
        """Those that wait for the user, without what the user left to its author."""
        return [e for e in self.entries if not e.delegated]


def delegation(event: dict[str, Any]) -> dict[str, Any] | None:
    """What the user said when leaving an entry to its author, if this event is that."""
    details = event.get("details") or {}
    note, by = origin.unsign(str(details.get("note", "")))
    if details.get("step_id") != "skip" or details.get("status") != "in-progress" or not note.startswith((CHOICE, ANOTHER_WAY)):
        return None
    return {"note": text.clean(note, multiline=True), "at": str(event["recorded_at"]), "by": by,
            "could_have_decided": note.startswith(CHOICE + COULD_HAVE), "find_another_way": note.startswith(ANOTHER_WAY),
            "remark": text.clean(note.partition(_REMARK)[2], multiline=True)}


def begun(walk: dict[str, Any]) -> bool:
    """The one rule for whether the user has begun with the steps, wherever in them the user is now."""
    return bool(walk["at"] or walk["done"] or walk["failed"] or walk["running"])


def _nowhere() -> dict[str, Any]:
    return {"at": 0, "done": [], "values": {}, "failed": {}, "running": None}


def _noted(walk: dict[str, Any]) -> list[str]:
    told = [f"step {n}: {note}" for n, note in sorted((walk.get("notes") or {}).items(), key=lambda row: int(row[0]))]
    return [*([str(walk["earlier"])] if walk.get("earlier") else []), *told]


def _all_notes(walk: dict[str, Any]) -> str:
    return "; ".join(_noted(walk))


def _steps(numbers: list[int]) -> str:
    *most, last = map(str, numbers)
    return f"steps {', '.join(most)} and {last}" if most else f"step {last}"


def _carried(walk: dict[str, Any], same: int, before: int, entry: Entry, moved: bool) -> dict[str, Any]:
    """The place in the steps after a change by their author. The first `same` steps are as they were, and what the user
    did there stays with its values; from the first changed one on all is open. `kept` says so in words.
    `moved`: they belong on another machine or in another directory now, where nothing is done yet.

    A value stays only if a step that stays printed it: a later one may have printed another under the same name."""
    same, sources = 0 if moved else same, walk.get("sources", {})
    later = any(n > same for n in [*walk["done"], *walk.get("ran", [])])
    total, last, running = len(entry.steps), walk.get("last") or {}, walk["running"]
    given = {"$" + s["gives"]["name"] for s in entry.steps[:same] if s.get("gives")}
    kept, lost = [n for n in walk["done"] if n <= same], [n for n in walk["done"] if same < n <= total]
    words = f"{_steps(kept).capitalize()} {'are' if len(kept) > 1 else 'is'} kept" if kept else ""
    if same < total:
        words += f", step {same + 1} is new." if kept else f"Step {same + 1} is new."
    else:
        words += (", and what came after is gone." if before > total else ".") if kept else ""
    if lost:
        words += f" You had done {_steps(lost)}; {'they are' if len(lost) > 1 else 'it is'} open again."
    if moved:
        words = "It belongs in another place now, so every step is open again."
    return {"at": min(walk["at"], same), "done": kept, "values": {
        k: v for k, v in walk["values"].items() if k in given and (sources[k] <= same if k in sources else not later)},
            **({"sources": kept_sources} if (kept_sources := {k: n for k, n in sources.items() if n <= same}) else {}),
            "failed": {n: how for n, how in walk["failed"].items() if int(n) <= same},
            "running": running if running and running["step"] <= same else None,
            **({"last": last} if type(last.get("step")) is int and last["step"] <= same else {}),
            **({"ran": ran} if (ran := [n for n in walk.get("ran", []) if n <= same]) else {}),
            **({"kept": words} if words and begun(walk) else {})}


def follow(entry: Entry, walk: dict[str, Any]) -> None:
    entry.at_step, entry.begun = walk["at"], begun(walk)


class Store:
    def __init__(self, invoke: Invoke, repo: str = "agentops", session: str = "terminal",
                 state_dir: Path | None = None) -> None:
        self.invoke, self.repo, self.session = invoke, repo, session
        base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
        self.state_dir = state_dir or Path(base) / "agentops" / "todo"
        self.told: Callable[[], None] = lambda: None  # called after something came of an entry
        self._gave_way: dict[str, bool] = {}  # requests that are over, and whether their author replaced them
        self._over: dict[str, list[str]] = {}  # what was recorded at requests that a later one follows
        self.quiet = False  # while the copy is read: nothing may ask the server
        self._raw: dict[str, dict[str, Any]] = {}  # the open requests as last read, with their history
        self.outbox = Outbox(self)

    # Reading

    def load(self) -> Loaded:
        """Open entries with their history. A bad one is set apart and the rest still works."""
        snapshots: list[dict[str, Any]] = []
        arguments: dict[str, Any] = {"limit": 100, "state": "open"}
        while True:
            page = self.invoke("list", arguments)
            snapshots += page["requests"]
            if len(page["requests"]) < 100:
                break
            arguments = {**arguments, "after_request_id": page["next_after_request_id"]}
        rows, known = [], self._raw or (self.read_copy() or {}).get("raw") or {}
        for snapshot in snapshots:
            row = known.get(snapshot["request_id"]) if entries.is_entry(snapshot) else None
            # A history never changes under the same revision.
            same = isinstance(row, dict) and (row.get("snapshot") or {}).get("revision") == snapshot["revision"]
            rows.append({**(row if same else {}), "snapshot": snapshot})
        loaded = self._build(rows)
        self._raw = {row["snapshot"]["request_id"]: row for row in rows if "events" in row}
        return loaded

    def _build(self, rows: list[dict[str, Any]], *, ask: bool = True) -> Loaded:
        """Entries from what the server said. Without `ask` nothing more is read, as from the copy."""
        found: list[Entry] = []
        others, unreadable = [], []
        for row in rows:
            snapshot = row["snapshot"]
            if not entries.is_entry(snapshot):
                others.append(snapshot)
                continue
            entry = entries.from_snapshot(snapshot)
            try:
                if entry is None:
                    raise ValueError
                found.append(self._with_history(entry, row, ask=ask))
            except Unreachable:
                raise
            except Exception:
                unreadable.append(snapshot)
        for entry in found:
            follow(entry, self.walk(entry))
        at = text.now()
        # An answer that the user waited for comes first.
        found.sort(key=lambda e: (not e.questions or bool(e.open_question), -e.score(at), e.created or at, e.key))
        adopted = {e.adopts for e in found if e.adopts}
        return Loaded(found, [o for o in others if o["request_id"] not in adopted], unreadable)

    def _events(self, request_id: str) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        after = 0
        while True:
            page = self.invoke("events", {"request_id": request_id, "after_revision": after, "limit": 100})
            events += page["events"]
            if len(page["events"]) < 100:
                return events
            after = page["next_after_revision"]

    def _with_history(self, entry: Entry, row: dict[str, Any] | None = None, *, ask: bool = True) -> Entry:
        """`row` keeps what was read, and spares reading it again."""
        row = {} if row is None else row
        if "events" not in row:  # revision 1 has nothing but its publication
            row["events"] = self._events(entry.request_id) if entry.revision > 1 else []
        events = row["events"]
        if events:
            review, deferral = "review", None
            if events[-1]["action"] == "deferred":  # anything later ends the wait, so only then is it asked
                if ask:
                    row["attention"] = self.invoke("attention", {"request_id": entry.request_id})
                review, deferral = row["attention"]["review"], row["attention"]["deferral"]
            entries.add_history(entry, events, review, deferral)
            for event in events:
                details = event.get("details") or {}
                if details.get("step_id") == "skip":
                    entry.delegated, entry.skip_status = delegation(event), str(details.get("status"))
        return entry

    def reload(self, entry: Entry) -> Entry:
        return self.fetch(entry.request_id)

    def fetch(self, request_id: str) -> Entry:
        fresh = entries.from_snapshot(self.invoke("get", {"request_id": request_id}))
        if fresh is None:
            raise StoreError("changed", "this entry was rewritten for another tool")
        return self._with_history(fresh)

    def record(self, entry: Entry, act: Callable[[Entry], None]) -> None:
        """Do an `act` of the user with an entry that was read a while ago. If the server has a newer one, only if
        the task is the same and it is still, or still not, left to its author. Agents and programs never repeat.

        An answer, or an agent that takes a question, changes the revision but not what the user agreed to.
        """
        now = entry
        for left in (2, 1, 0):
            try:
                act(now)
                return
            except StoreError as exc:
                if not left or exc.code not in ("revision-conflict", "request-not-open"):
                    raise
            now = self.reload(entry)
            if now.state != "open" or now.delegated != entry.delegated or not entries.same_task(entry, now):
                raise StoreError("changed", "the entry changed") from None

    def do(self, entry: Entry, what: str, args: dict[str, Any]) -> None:
        """An act of the user by its name, as it stands in the outbox."""
        {"done": self.done, "ask": self.ask, "partly": self.partly, "later": self.later, "drop": self.close_for_good,
         "delegate": self.delegate}[what](entry, **args, **({"by_user": True} if what == "done" else {}))
        if what == "done":
            self.forget_walk(entry)

    def after(self, entry: Entry, what: str) -> None:
        """What is left to do for an act that arrived without an answer."""
        if what == "drop" and entry.state == "open" and entry.links and entry.skip_status == "blocked":
            self._unlink(entry)  # it was cut off between the reason and this
        if what == "done":
            self.forget_walk(entry)

    def gone(self, entry: Entry) -> str:
        """Why an entry that was open is not on the list any more. "" while it is, or while its author replaces it."""
        history = self.generations(entry.key)
        if not history or history[-1]["state"] == "open":
            return ""
        end = self.ending(history[-1])
        if end["kind"] == "withdrawn":
            why = end["note"].removeprefix(WITHDRAWN)
            return "" if why.startswith(REPLACED) else f"Its author withdrew it: {why or 'without a reason'}"
        return f"It was closed ({end['state']}): {end['note']}"

    def generations(self, key: str) -> list[dict[str, Any]]:
        """Every request that this key has had, oldest first."""
        found = []
        for generation in range(1, 200):
            try:
                found.append(self.invoke("get", {"request_id": entries.request_id(self.repo, key, generation)}))
            except StoreError as exc:
                if exc.code == "not-found":
                    break
                raise
        return found

    def ending(self, snapshot: dict[str, Any]) -> dict[str, Any]:
        """How a request ended: `done`, `not doing it`, `withdrawn` or `open`, with the note and who recorded it.

        `kind` is finer: a program found it `settled`, or the user `decided`, `dropped` it, has it `done`
        or left it to the author, `delegated`.
        """
        still_open = snapshot["state"] == "open"
        if still_open and snapshot["revision"] == 1:
            return {"state": "open", "note": "", "kind": "open"}
        note, skipped, by = "", snapshot["state"] == "declined", origin.unsign("")[1]
        facts: dict[str, Any] = {}
        left = None
        for event in self._events(snapshot["request_id"]):
            details = event.get("details") or {}
            if event["action"] == "performed-reported":
                note, skipped = str(details.get("note", "")), False
            elif event["action"] == "declined":
                note = str(details.get("reason", ""))
            elif details.get("step_id") == "skip":
                note, skipped = str(details.get("note", "")), details.get("status") == "blocked"
                if details.get("status") != "completed":
                    left = delegation(event)
            else:
                continue
            facts = origin.facts(note)
            note, by = origin.unsign(note)
        at = str(snapshot["updated_at"])
        if still_open:
            return {"state": "open", "note": "", "kind": "open"} | (
                {"kind": "delegated", "taken": None, **left} if left else {})
        word = "not doing it" if skipped else "withdrawn" if snapshot["state"] in ("withdrawn", "superseded") else "done"
        kind = {"not doing it": "dropped", "withdrawn": "withdrawn"}.get(word, "done")
        if kind == "withdrawn" and left:
            return {"state": "delegated", "kind": "delegated", **left, "at": at, "taken": text.clean(note, multiline=True)}
        if kind == "done" and note.startswith((settled.MARK, FOUND_BY_CHECK)):
            kind = "settled"
        elif kind == "done" and note.startswith("Decision: "):
            kind = "decided"
        return {"state": word, "note": text.clean(note, multiline=True), "at": at, "kind": kind, "by": by,
                **({"facts": facts} if facts else {})}

    # Writing. Every write names the revision that was read; a retry repeats the same key.

    def _write(self, operation: str, request_id: str, revision: int, **arguments: Any) -> int:
        body = {"request_id": request_id, "expected_revision": revision, **arguments}
        digest = hashlib.sha256(json.dumps([operation, body], sort_keys=True).encode()).hexdigest()
        return int(self.invoke(operation, {**body, "idempotency_key": f"todo-{digest[:40]}"})["revision"])

    def _step(self, entry: Entry, step_id: str, status: str, note: str, *, by_user: bool = True) -> None:
        if not entry.links:
            raise StoreError("no-link", "this entry is not linked to any work")
        link = entry.links[0]

        def write(now: Entry) -> None:
            entry.revision = self._write("progress", entry.request_id, now.revision, work_item_id=link["work_item_id"],
                                         session_id=link["session_id"], step_id=step_id, status=status, note=note[:2048])

        self.record(entry, write) if by_user else write(entry)

    def _freshen(self, entry: Entry) -> None:
        """The owner accepts a start or a deferral only on a fresh request.

        A changed work item or an old check makes it stale for good, so link the item
        again and extend the time. `checked_at` stays as it is: nothing was checked here.
        """
        if not entry.stale:
            return
        for link in [d for d in entry.links if d["source_changed"]]:
            item = link["work_item_id"]
            entry.revision = self._write("dependent-add", entry.request_id, entry.revision, dependant={
                "work_item_id": item, "session_id": f"todo-refresh-{entry.revision}"})
            entry.revision = self._write("dependent-withdraw", entry.request_id, entry.revision,
                                         work_item_id=item, session_id=link["session_id"])
        packet = self.invoke("get", {"request_id": entry.request_id})["packet"]
        packet["blocker"]["fresh_until"] = text.stamp(text.now() + timedelta(days=14))
        entry.revision = self._write("revise", entry.request_id, entry.revision, packet=packet)
        entry.links = [d for d in self.invoke("get", {"request_id": entry.request_id})["dependants"]
                       if d["state"] == "active"]
        entry.stale = False

    def start(self, entry: Entry) -> None:
        """Reserve the attempt before anything runs."""
        self._freshen(entry)
        if entry.started:
            self._step(entry, "do", "blocked", "The earlier attempt ended without a result.")
        self._step(entry, "do", "in-progress", "Started from the list.")
        entry.started = text.stamp(text.now())

    def begin(self, entry: Entry) -> None:
        """The user sits down for it. Doing that again changes nothing."""
        if not entry.started:
            self._freshen(entry)
            self._step(entry, "do", "in-progress", origin.signed("The user started it.", origin.USER))
            entry.started = text.stamp(text.now())

    def partly(self, entry: Entry, left: str, facts: dict[str, Any] | None = None) -> None:
        """A part is done. It stays on the list, with what is left."""
        if entry.do_status == "blocked" and not entry.started:
            self._freshen(entry)
            self._step(entry, "do", "in-progress", "The user went on with it.")
        note = self.with_notes(entry, entries.PARTLY + entries.LEFT + left, facts=facts)
        self._step(entry, "do", "blocked", origin.signed(note, origin.USER, facts=facts))
        entry.started, entry.do_status = "", "blocked"
        entry.left = {"note": note, "at": text.stamp(text.now()), "by": origin.unsign("")[1]}
        self.told()

    def failed(self, entry: Entry, note: str, facts: dict[str, Any] | None = None) -> None:
        note = self.with_notes(entry, note, facts=facts)
        self._step(entry, "do", "blocked", origin.signed(note, origin.USER, facts=facts))
        entry.started = ""
        self.told()

    def done(self, entry: Entry, note: str, *, by_user: bool, facts: dict[str, Any] | None = None) -> None:
        note = origin.signed(self.with_notes(entry, note, facts=facts), origin.USER if by_user else origin.PROGRAM, facts=facts)
        entry.revision = self._write("report-performed", entry.request_id, entry.revision, outcome="performed",
                                     note=note)
        if by_user:
            # Confirms it for good where the profile may do that. Without that right the
            # report above stands and the entry has left the list all the same.
            try:
                self._write("attest", entry.request_id, entry.revision, statement=note,
                            performed_at=text.stamp(text.now()))
            except StoreError:
                pass
        self.told()

    def later(self, entry: Entry, until: str) -> None:
        self._freshen(entry)
        entry.revision = self._write("defer", entry.request_id, entry.revision,
                                     trigger={"kind": "until", "until": until})
        self.told()

    def close_for_good(self, entry: Entry, reason: str) -> None:
        reason = origin.signed(self.with_notes(entry, reason), origin.USER)
        try:
            entry.revision = self._write("decline", entry.request_id, entry.revision, reason=reason)
            self.told()
            return
        except Unreachable:
            raise
        except StoreError as exc:
            if exc.code == "revision-conflict":
                raise
        # This profile may not decline: keep the reason, then take the entry off the list.
        if entry.skip_status == "blocked":  # taken back from its author before
            self._freshen(entry)
            self._step(entry, "skip", "in-progress", "Looked at again.")
        self._step(entry, "skip", "blocked", reason)
        self._unlink(entry)
        self.told()

    def delegate(self, entry: Entry, *, person: bool, could_have: bool = False, remark: str = "") -> None:
        """The user leaves it to the author. The request stays open until the author takes it.

        So the server never holds it as something that a person did or decided: sessions that wait for a
        resolved request would go on as if it were approved.
        """
        note = ANOTHER_WAY if person else CHOICE + (COULD_HAVE if could_have else "") + LIMIT
        self._freshen(entry)
        self._step(entry, "skip", "in-progress", origin.signed(
            self.with_notes(entry, note + (_REMARK + remark if remark else "")), origin.USER))
        self.told()

    def take_back(self, entry: Entry) -> None:
        self._step(entry, "skip", "blocked", origin.signed("The user took it back.", origin.USER))

    def take(self, entry: Entry, words: str) -> None:
        """Its author takes what the user left to it. That ends the request."""
        if not entry.delegated:
            raise StoreError("not-yours", "the user has not left this entry to you")
        self.withdraw(entry, words, "Taken by its author: ")

    def _unlink(self, entry: Entry) -> None:
        for link in entry.links:
            entry.revision = self._write("dependent-withdraw", entry.request_id, entry.revision,
                                         work_item_id=link["work_item_id"], session_id=link["session_id"])

    def ask(self, entry: Entry, question: str) -> None:
        """A question, or the report of a step that went wrong."""
        if entry.questions:  # the step is still marked from the last question
            self._freshen(entry)
            self._step(entry, "ask", "in-progress", "Another question.")
        self._step(entry, "ask", "blocked", origin.signed(self.with_notes(entry, question, QUESTION), origin.USER))
        self.told()

    # For agents

    def answer(self, entry: Entry, reply: str) -> None:
        question = entry.open_question
        if question is None:
            raise StoreError("no-question", "there is no open question on this entry")
        at, seen = text.stamp(text.now()), max((a["to"] for a in entry.answers), default=0)
        # Questions asked in a row are answered together, each with a word, so that none looks forgotten.
        entry.answers = [*entry.answers, *({"to": q["revision"], "answer": "See the answer to your next question.", "at": at}
                                           for q in entry.questions if seen < q["revision"] < question["revision"]),
                         {"to": question["revision"], "answer": reply, "at": at}][-5:]
        packet = self.invoke("get", {"request_id": entry.request_id})["packet"]
        for step in packet["procedure"]["steps"]:
            if step["step_id"] == "ask":
                while len(kept := json.dumps(entry.answers, sort_keys=True, ensure_ascii=False)) > 4096:
                    if len(entry.answers) == 1:
                        raise StoreError("too-long", "the answer is too long: keep it short")
                    entry.answers = entry.answers[1:]  # the oldest makes room
                step["partial_progress"] = kept
        entry.revision = self._write("revise", entry.request_id, entry.revision, packet=packet)

    def note_question(self, entry: Entry, state: str, *, who: str = "", why: str = "", until: datetime | None = None,
                      mark: str = "", tries: int = 0) -> None:
        """Write who has the open question, or why it waits. Two at once: the server lets only the first write."""
        last = entry.open_question
        if last is None:
            raise StoreError("no-question", "there is no open question on this entry")
        now, old = text.now(), questions.record(entry)
        since = old["since"] if old and old["state"] == state and old["mark"] == mark else text.stamp(now)
        asked = {"to": last["revision"], "state": state, "who": who, "why": why[:300], "mark": mark, "tries": tries,
                 "since": since, "until": text.stamp(until or now + questions.LAPSES)}
        packet = self.invoke("get", {"request_id": entry.request_id})["packet"]
        for step in packet["procedure"]["steps"]:
            if step["step_id"] == "ask":
                step["verification"] = json.dumps(asked, sort_keys=True, ensure_ascii=False)
        entry.revision = self._write("revise", entry.request_id, entry.revision, packet=packet)
        entry.asked = asked

    def pick(self, entry: Entry, who: str, mark: str) -> None:
        """Take the open question. Doing it again is the sign of life; without one it is free after ten minutes."""
        now, old = questions.status(entry), questions.record(entry)
        if now and now.state == questions.WITH and old and old["mark"] != mark:
            raise StoreError("taken", f"this question is {now.words}")
        try:
            self.note_question(entry, questions.WITH, who=who, mark=mark, tries=old["tries"] if old else 0)
        except StoreError as exc:
            if exc.code == "revision-conflict":
                raise StoreError("taken", "somebody else was faster, or the entry changed; read it again") from None
            raise

    def withdraw(self, entry: Entry, reason: str, how: str = WITHDRAWN) -> None:
        who = origin.me()
        self._step(entry, "skip", "completed", origin.signed(
            self.with_notes(entry, how + reason), origin.AUTHOR, f"{who['agent']}, session {who['session']}"), by_user=False)
        self._unlink(entry)
        self.told()

    def put(self, entry: Entry, again: str = "") -> str:
        """Add or update by key. What the user closed comes back only with a new reason."""
        entry.again = again
        history = self.generations(entry.key)
        if history and history[-1]["state"] != "open":
            end = self.ending(history[-1])
            if end["state"] != "withdrawn" and not again:
                raise StoreError("closed-by-user", f"this was already closed ({end['state']}: {end['note']}). "
                                                   "Add it again only with a new reason, using --again")
        mine = {**origin.me(), "at": text.stamp(text.now())}
        if not history or history[-1]["state"] != "open":
            entry.author = {"added": mine}
            self._publish(entry, len(history) + 1)
            return "added"
        snapshot = history[-1]
        old = entries.from_snapshot(snapshot)
        if old is None:  # a full entry replaces an unreadable one
            entry.author = {"added": mine}
            self._write("revise", snapshot["request_id"], snapshot["revision"], packet=entries.to_packet(entry))
            return "repaired"
        self._with_history(old)
        if old.delegated and not again:
            raise StoreError("left-to-you", "the user left this to you: end it with `agentops todo take`, or add it again "
                                            "with --again and why it needs the user")
        entry.answers, entry.again, entry.kept = old.answers, again or old.again, old.kept
        entry.asked = old.asked
        if not entry.adopts:
            entry.adopts, entry.adopts_title = old.adopts, old.adopts_title
        for item in sorted(set(entry.items) - set(old.items)):
            old.revision = self._write("dependent-add", old.request_id, old.revision, dependant={
                "work_item_id": item, "session_id": self.session})
        entry.author = old.author
        if not old.delegated and entries.to_packet(entry) == snapshot["packet"]:
            return "unchanged"
        entry.author = {**old.author, "changed": mine}
        packet = entries.to_packet(entry)
        try:
            if old.delegated:  # it comes back as a new request, so that what the user said stays with the old one
                raise StoreError("step-unsettled")
            self._write("revise", old.request_id, old.revision, packet=packet)
            return "updated"
        except StoreError as exc:
            if exc.code != "step-unsettled":
                raise
        if old.open_question:
            raise StoreError("question-open", "the user asked something about this entry; answer that first")
        # A changed task after a failed attempt or a question is a new request at the owner.
        entry.answers, entry.asked = [], None
        self.withdraw(old, REPLACED)
        self._publish(entry, len(history) + 1)
        return "replaced"

    def _publish(self, entry: Entry, generation: int, packet: dict[str, Any] | None = None) -> None:
        request_id = entries.request_id(self.repo, entry.key, generation)
        self.invoke("publish", {
            "request_id": request_id, "packet": packet or entries.to_packet(entry),
            # An entry that comes back stays with the sessions that asked for it.
            "dependants": [{"work_item_id": d["work_item_id"], "session_id": d["session_id"]} for d in entry.links]
            or [{"work_item_id": item, "session_id": self.session} for item in entry.items],
            "idempotency_key": f"todo-add-{request_id[4:]}"})

    # Where the user is in the steps. It stays on this machine, because it holds values from the output.

    def _walk_file(self, entry: Entry) -> Path:
        return self._steps_file(entry.request_id)

    def _steps_file(self, request_id: str) -> Path:
        return self.state_dir / f"steps-{request_id}.json"

    def _before(self, entry: Entry) -> str:
        """What the user noted here at an earlier request of the same key, unless an outcome has it already.

        Looked up by whoever reads: the author may have corrected the entry on another machine.
        """
        ids: list[str] = []
        for generation in range(1, 200):
            request_id = entries.request_id(self.repo, entry.key, generation)
            if request_id == entry.request_id:
                break
            ids.append(request_id)
        else:
            return ""
        for place in range(len(ids) - 1, -1, -1):
            try:
                doc = json.loads(self._steps_file(ids[place]).read_text(encoding="utf-8"))
                notes = _noted(doc)
            except (OSError, ValueError, TypeError, AttributeError):
                continue
            if notes:
                recorded = [told for request_id in ids[place:] for told in self._recorded(request_id)]
                return "; ".join(note for note in notes if not any(
                    re.search(re.escape(note) + r"(?=; step \d|\n|$)", told) for told in recorded))
        return ""

    def _recorded(self, request_id: str) -> list[str]:
        """The user's notes in what was recorded at a request that is over, less its replacement by its author."""
        if request_id not in self._over:
            try:
                if self.quiet:
                    return []
                events = self._events(request_id)
            except StoreError:
                return []  # a note shown twice does less harm than one that is lost
            said = [str(value) for event in events for value in (event.get("details") or {}).values()]
            self._over[request_id] = [words.partition(NOTES)[2] for words in said
                                      if NOTES in words and REPLACED not in words.partition(NOTES)[0]]
        return self._over[request_id]

    def _replaced(self, entry: Entry) -> dict[str, Any]:
        """The place that was kept at the request before this one, if its author only replaced it."""
        ids = []
        for generation in range(1, 200):
            request_id = entries.request_id(self.repo, entry.key, generation)
            if request_id == entry.request_id:
                break
            ids.append(request_id)
        else:
            return {}
        place = next((n for n in range(len(ids) - 1, -1, -1) if self._steps_file(ids[n]).exists()), -1)
        if place < 0 or self.quiet:
            return {}
        try:
            for request_id in ids[place:]:
                if request_id not in self._gave_way:
                    self._gave_way[request_id] = any(
                        REPLACED in str(value).partition(NOTES)[0] for event in self._events(request_id)
                        for value in (event.get("details") or {}).values())
            if all(self._gave_way[request_id] for request_id in ids[place:]):
                return dict(json.loads(self._steps_file(ids[place]).read_text(encoding="utf-8")))
        except (StoreError, OSError, ValueError, TypeError):
            pass
        return {}

    def walk(self, entry: Entry) -> dict[str, Any]:
        """The next step (from 0), the numbers of the steps that are done, and the values found so far.

        `failed` has the steps that failed and were passed over, with how; `running` a step whose end was not seen.
        `ran` and `notes`, if any: the steps whose command ran from here, and what the user noted at a step.
        `earlier`: the notes at steps that its author has changed since. `last`: the step that was copied or run last
        and of which the user did not say how it went, as `step`, `how`, `at` and for one that ran `code` and `good`.
        `sources`: which step printed a value.
        `kept`: after a change by its author, in words, what stayed. It is there until the place is saved again.
        """
        earlier, own = "", True
        try:
            try:
                saved = self._walk_file(entry).read_text(encoding="utf-8")
            except FileNotFoundError:
                earlier, own = self._before(entry), False
                if not (doc := self._replaced(entry)):
                    raise
            else:
                doc = json.loads(saved)
            moved = "where" in doc and doc["where"] != entry.where
            changed, each = moved or doc["steps"] != entries.steps_digest(entry), doc.get("each") or []
            if own:
                earlier = _all_notes(doc) if changed else str(doc.get("earlier") or "")
            if "check" in doc and doc["check"] != entry.check:  # what the old one said does not count for the new one
                for name in ("last", "running"):
                    if doc.get(name) and doc[name]["step"] > len(each):
                        doc[name] = None
            if ((not changed or each) and type(doc["at"]) is int
                    and 0 <= doc["at"] <= (len(each) if changed else len(entry.steps)) and all(type(n) is int for n in doc["done"])
                    and all(isinstance(v, str) for v in doc["values"].values())):
                failed = {str(int(n)): str(how) for n, how in doc.get("failed", {}).items()}
                running = doc.get("running")
                if running:
                    running = {"step": int(running["step"]), "at": text.stamp(text.parse_time(running["at"]))}
                found = {"at": doc["at"], "done": doc["done"], "values": doc["values"], "failed": failed,
                        "running": running or None,
                        **({"earlier": earlier} if earlier else {}),
                        **({"sources": {str(k): int(n) for k, n in doc["sources"].items()}} if doc.get("sources") else {}),
                        **({"last": doc["last"]} if isinstance(doc.get("last"), dict) else {}),
                        **({"ran": sorted({int(n) for n in doc["ran"]})} if doc.get("ran") else {}),
                        **({"notes": {str(int(n)): str(note) for n, note in doc["notes"].items()}} if doc.get("notes") else {})}
                if own and not changed:
                    return found
                same = next((n for n, (old, new) in enumerate(zip(each, entries.step_digests(entry))) if old != new),
                            min(len(each), len(entry.steps)))
                return {**_carried(found, same, len(each), entry, moved), **({"earlier": earlier} if earlier else {})}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass
        return {**_nowhere(), **({"earlier": earlier} if earlier else {})}

    def notes(self, entry: Entry) -> str:
        """What the user noted at the steps, in one line. It is only on this machine until something is recorded."""
        return _all_notes(self.walk(entry))

    def with_notes(self, entry: Entry, note: str, room: int = 0, facts: dict[str, Any] | None = None) -> str:
        """The text of a record with those notes at its end. They stay whole; a longer text before them is cut visibly."""
        notes = self.notes(entry)
        end = NOTES + notes if notes else ""
        if end and note.endswith(end):
            return note
        # Without a given room: what the server keeps, less who recorded it and the facts.
        most = (room or 2048 - 170 - (len(json.dumps(facts)) if facts else 0)) - len(end)
        return (note if len(note) <= most else note[:most - 6] + " [...]") + end

    def save_walk(self, entry: Entry, state: dict[str, Any]) -> None:
        # A value that looks like a secret is asked for again instead of being kept.
        state = {k: v for k, v in state.items() if k != "kept" and (v or k not in ("ran", "notes", "earlier", "last", "sources"))}
        kept = {k: v for k, v in state["values"].items() if shell.mask(f"{k[1:]}={v}") == f"{k[1:]}={v}"}
        self._save(self._walk_file(entry), {**state, "values": kept, "steps": entries.steps_digest(entry),
                                            "each": entries.step_digests(entry), "where": entry.where, "check": entry.check})

    def forget_walk(self, entry: Entry) -> None:
        try:
            self._walk_file(entry).unlink(missing_ok=True)
        except OSError:
            pass

    # What a program found out by itself

    def settle(self, entry: Entry, evidence: str) -> None:
        if begun(self.walk(entry)):  # perhaps only since the list was read
            raise StoreError("changed", "the user is in the middle of its steps")
        self.done(entry, settled.MARK + evidence, by_user=False)
        self.forget_walk(entry)

    def mark(self, entry: Entry, reason: str) -> None:
        """Keep why an entry may no longer be needed, or take that back with an empty reason."""
        if entry.later:  # a change of the request would end the wait that the user chose
            return
        snapshot = self.invoke("get", {"request_id": entry.request_id})
        if snapshot["revision"] != entry.revision:
            raise StoreError("changed", "this entry changed in the meantime")
        packet = snapshot["packet"]
        do = next(s for s in packet["procedure"]["steps"] if s["step_id"] == "do")
        meta = json.loads(do["partial_progress"])
        # Another reason for the same doubt gives its author no more time.
        entry.doubt = meta["doubt"] = {"reason": reason[:600], "at": (entry.doubt or {}).get("at") or text.stamp(text.now())} if reason else None
        do["partial_progress"] = json.dumps(meta, sort_keys=True, ensure_ascii=False)
        if len(do["partial_progress"]) > 4096:
            raise StoreError("too-long", "there is no room to keep the reason")
        entry.revision = self._write("revise", entry.request_id, entry.revision, packet=packet)

    # Requests of other tools

    def adopt(self, request_id: str, entry: Entry, again: str = "") -> str:
        """Put an entry on the list that stands for the request of another tool. Closing it reports to that request."""
        other = self.foreign(request_id)
        taken = next((e.key for e in self.load().entries if e.adopts == request_id and e.key != entry.key), "")
        if taken:
            raise StoreError("adopted", f"the entry {taken} stands for it already")
        entry.adopts = request_id
        title = other["packet"].get("required_outcome") if isinstance(other.get("packet"), dict) else ""
        entry.adopts_title = " ".join(text.clean(title if isinstance(title, str) else "").split())[:300]
        entry.items = sorted({*entry.items, *(d["work_item_id"] for d in other["dependants"] if d["state"] == "active")})
        return self.put(entry, again)

    def foreign(self, request_id: str) -> dict[str, Any]:
        """An open request that was not written for this list."""
        try:
            other = self.invoke("get", {"request_id": request_id})
        except StoreError as exc:
            if exc.code == "not-found":
                raise StoreError("not-found", f"there is no request {text.clean(request_id)}") from None
            raise
        if entries.is_entry(other):
            raise StoreError("own-entry", "that request is an entry of this list: use its name")
        if other["state"] != "open":
            raise StoreError("request-not-open", f"that request is {text.clean(other['state'])} already")
        return dict(other)

    def withdraw_foreign(self, request_id: str, reason: str) -> str:
        """Take back the request of another tool, by the word of the agent that looked at it. Says what came of it."""
        who = origin.me()
        return self._end_foreign(self.foreign(request_id), origin.signed(
            WITHDRAWN + reason, origin.AUTHOR, f"{who['agent']}, session {who['session']}"))

    def _end_foreign(self, other: dict[str, Any], note: str) -> str:
        """End it without a result. Its history gets the note where one of its steps can take it."""
        request_id, revision = other["request_id"], other["revision"]
        links = [d for d in other["dependants"] if d["state"] == "active"]
        if not links:
            raise StoreError("no-dependant", "nothing was withdrawn: no session waits for that request any more, and only such a "
                                             "link can be withdrawn. It stays open until a person declines it")
        noted = False
        step = next((s["step_id"] for s in (other["packet"].get("procedure") or {}).get("steps") or []), "")
        if step and links:
            try:
                revision = self._write("progress", request_id, revision, work_item_id=links[0]["work_item_id"],
                                       session_id=links[0]["session_id"], step_id=step, status="blocked", note=note[:2048])
                noted = True
            except Unreachable:
                raise
            except StoreError:
                pass  # the reason is lost there, but the request goes
        for link in links:
            revision = self._write("dependent-withdraw", request_id, revision, work_item_id=link["work_item_id"],
                                   session_id=link["session_id"])
        state = self.invoke("get", {"request_id": request_id})["state"]
        return ("withdrawn" if state == "withdrawn" else f"its links are withdrawn, but the request is still {text.clean(state)}") + (
            "" if noted else "; the reason could not be kept with it")

    def report_adopted(self) -> list[tuple[str, Entry, str]]:
        """Tell the requests of other tools what came of the entries that stand for them. Rows are like those of the sweep."""
        waiting = {o["request_id"]: o for o in self.load().others}
        rows: list[tuple[str, Entry, str]] = []
        if not waiting:
            return rows
        closed = self.closed(text.now() - timedelta(days=30), "reported-performed", "verifying", "resolved", "declined", "withdrawn")
        for snapshot in sorted(closed, key=lambda s: s["updated_at"], reverse=True):
            entry = entries.from_snapshot(snapshot)
            other = waiting.pop(entry.adopts, None) if entry else None  # only what came of it last counts
            if entry is None or other is None:
                continue
            end = self.ending(snapshot)
            if end["kind"] not in ("done", "decided", "settled", "dropped"):
                continue  # withdrawn or left to an agent: the request itself still waits
            note = origin.signed(f"The entry {entry.key} stands for this in agentops todo. It was closed there: {end['kind']}. "
                                 f"{end['note']}", origin.PROGRAM)
            try:
                if end["kind"] == "dropped":
                    self._end_foreign(other, note)  # only a person may decline
                else:
                    self._write("report-performed", entry.adopts, other["revision"], outcome="performed", note=note)
                rows.append(("reported", entry, f"to the request {entry.adopts}"))
            except Unreachable:
                raise
            except StoreError as exc:
                rows.append(("not reported", entry, f"to the request {entry.adopts}: {text.clean(exc)}"))
        return rows

    def closed(self, since: datetime, *states: str) -> list[dict[str, Any]]:
        """Requests of this list in these states that changed since then."""
        rows = []
        for state in states:
            after = ""
            while True:
                page = self.invoke("list", {"limit": 100, "state": state, **({"after_request_id": after} if after else {})})
                rows += [s for s in page["requests"] if entries.is_entry(s) and text.parse_time(s["updated_at"]) >= since]
                if len(page["requests"]) < 100:
                    break
                after = page["next_after_request_id"]
        return rows

    def recently_settled(self, days: int = 7) -> list[tuple[Entry, str]]:
        """Entries that left the list without the user, newest first, with the evidence."""
        return self.recently_closed(days)[0]

    def recently_closed(self, days: int = 7) -> tuple[list[tuple[Entry, str]], list[tuple[Entry, str]]]:
        """What left the list, newest first: without the user, with the evidence; and by the user, with what they said."""
        waiting = {e.key for e in self.load().entries}
        rows = self.closed(text.now() - timedelta(days=days), "reported-performed", "declined", "withdrawn")
        settled, mine = [], []
        for snapshot in sorted(rows, key=lambda s: s["updated_at"], reverse=True):
            entry, end = entries.from_snapshot(snapshot), self.ending(snapshot)
            note = end["note"]
            if entry and entry.key not in waiting and end["kind"] in ("settled", "done", "decided", "dropped"):
                waiting.add(entry.key)  # only the last request of a key counts
                (settled if end["kind"] == "settled" else mine).append((entry, note))
        return settled, mine

    def bring_back(self, entry: Entry) -> None:
        """The user says that it is still needed. No program takes it off again."""
        entry.kept = True
        self._once_more(entry, "You brought it back after a program found it settled.", len(self.generations(entry.key)) + 1)

    def _once_more(self, entry: Entry, why: str, generation: int) -> None:
        entry.doubt, entry.again, entry.answers, entry.asked = None, why, [], None  # those belong to the old request
        packet = entries.to_packet(entry)
        packet["blocker"]["fresh_until"] = text.stamp(text.now() + timedelta(days=14))
        self._publish(entry, generation, packet)
        entry.request_id = entries.request_id(self.repo, entry.key, generation)

    def reopen(self, entry: Entry, what: str, words: str) -> Entry:
        """Take back an act of the user that the server has. The entry as it is then."""
        if what == "later":
            now = self.reload(entry)
            if now.state == "open" and now.later:
                self._write("defer-clear", now.request_id, now.revision)
        elif what == "delegate":
            now = self.reload(entry)
            if now.state != "open":
                raise StoreError("changed", "its author has taken it already")
            if now.delegated:
                self.take_back(now)
        else:
            history = self.generations(entry.key)
            if history[-1]["request_id"] != entry.request_id:
                raise StoreError("changed", "its author has put it on the list again")
            now = entries.from_snapshot(history[-1])
            if now is None:
                raise StoreError("changed", "this entry was rewritten for another tool")
            if history[-1]["state"] != "open":
                now.links = now.links or [{"work_item_id": d["work_item_id"], "session_id": d["session_id"]}
                                          for d in history[-1]["dependants"]]
                now.items = now.items or sorted({d["work_item_id"] for d in now.links})
                self._once_more(now, REOPENED + words, len(history) + 1)
        self.told()
        return self.reload(now)

    # The copy for when the server is away

    def save_copy(self, found: list[Entry], without: set[str] | None = None) -> None:
        self._raw = {request_id: row for request_id, row in self._raw.items() if request_id not in (without or ())}
        self._save(self.state_dir / "last-list.json",
                   {"at": text.stamp(text.now()), "entries": [entries.as_json(e) for e in found], "raw": self._raw})

    def copied(self) -> tuple[Loaded, datetime] | None:
        """The list as it was read last, and when. Nothing is asked, so it may be wrong by now."""
        copy, self.quiet = self.read_copy(), True
        try:
            return (self._build(list(copy["raw"].values()), ask=False), text.parse_time(copy["at"])) if copy else None
        except Exception:  # noqa: BLE001 - from an older version, or damaged: then the server tells
            return None
        finally:
            self.quiet = False

    def _save(self, path: Path, doc: Any) -> bool:
        """Whether it could be written."""
        try:
            self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            part = path.with_suffix(f".{os.getpid()}")
            fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(doc, handle)
            os.replace(part, path)
            return True
        except OSError:
            return False

    def read_copy(self) -> dict[str, Any] | None:
        try:
            doc = json.loads((self.state_dir / "last-list.json").read_text(encoding="utf-8"))
            text.parse_time(doc["at"])
            return doc if isinstance(doc["entries"], list) else None
        except (OSError, ValueError, KeyError, TypeError):
            return None
