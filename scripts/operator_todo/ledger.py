"""What came of the entries, as durable events in the user's audit ledger (auditctl).

The server's own history of each entry is the source. A pass reads what changed since the last complete
pass and adds the events that the ledger does not have yet. So nothing waits for it, a missing auditctl or
server only delays it, and no event is written twice.

An event never holds what a command printed or what the user typed. It names the entry, where both can be read.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, NamedTuple, TextIO

from . import origin, screen, settled, shell, text
from .actions import Config
from .entry import PARTLY, Entry, from_snapshot
from .store import Store, StoreError, delegation

TYPE, SOURCE = "todo.outcome", "agentops-todo"
CLOSED = ("reported-performed", "verifying", "resolved", "declined", "withdrawn", "superseded")
FIRST = timedelta(days=30)  # how far the first pass looks back
MARGIN = timedelta(hours=1)  # what the server wrote while the last pass was reading
COMMANDS = 4500  # bytes of all commands in one event
MOST = 7000  # bytes of one event; auditctl refuses a line over 16384, which holds it twice and its own fields
OUTCOMES = {"done": "done", "decided": "decided", "settled": "settled by a program", "dropped": "dropped",
            "withdrawn": "withdrawn", "delegated": "left to its author", "taken": "taken by its author", "partly": "partly done", "failed": "failed",
            "later": "put off"}


class LedgerError(RuntimeError):
    """Why nothing can be recorded or read now, in words for the reader."""


class Refused(LedgerError):
    """auditctl did not take this one, for example because its database is locked."""


class TooBig(Refused):
    """It never will take this one, whole."""


# Where it is kept

def program() -> str:
    """Our auditctl. The Linux tool of the same name is a compiled program (see hooks/auditctl-resolve.sh)."""
    fixed = os.environ.get("AUDITCTL_BIN")
    places = [Path(fixed)] if fixed else [] if fixed is not None else [
        *(Path(p) / "auditctl" for p in os.environ.get("PATH", "").split(":") if p), Path.home() / ".local/bin/auditctl"]
    for place in places:
        try:
            if place.is_file() and os.access(place, os.X_OK):
                with place.open("rb") as handle:
                    if handle.read(4) != b"\x7fELF":
                        return str(place)
        except OSError:
            continue
    raise LedgerError("auditctl is not here")


def folder(config: Config) -> Path:
    """The ledger of the workspace. One inside a Git repository is refused, because entries of private
    projects could be committed there."""
    place = (config.ledger or config.workspace).expanduser()
    if not (place / ".auditctl" / "auditctl.db").is_file() or not (place / ".auditctl-id").is_file():
        raise LedgerError(f"there is no audit ledger in {place}; name its folder as `ledger` in {Config.path()}")
    place = place.resolve()
    # An empty `.git` folder is no repository; a worktree has a file of that name.
    if any((above / ".git").is_file() or (above / ".git" / "HEAD").exists() for above in (place, *place.parents)):
        raise LedgerError(f"the ledger in {place} lies in a Git repository, where private entries could be committed; name "
                          f"another folder as `ledger` in {Config.path()}")
    return place


def _auditctl(place: Path, *args: str) -> str:
    # A shell with direnv may point auditctl at the ledger of a repository.
    env = {k: v for k, v in os.environ.items() if k not in ("AUDITCTL_DB", "AUDITCTL_ARTIFACTS_ROOT")}
    try:
        done = subprocess.run([program(), *args], cwd=place, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LedgerError(f"auditctl did not answer ({type(exc).__name__})") from None
    if done.returncode:
        said = text.clean(done.stderr.strip())
        raise (TooBig if re.search(r"exceeds the \d+-byte .*limit", said) else Refused)(f"auditctl refused: {text.clip(said, 200)}")
    return done.stdout


def events(config: Config) -> list[dict[str, Any]]:
    """All that is recorded, oldest first. Not by time: when it was written says little about when it happened."""
    raw = _auditctl(folder(config), "list", "--type", TYPE, "--source", SOURCE, "--limit", "1000000", "--json")
    try:
        rows = [row["metadata"] for row in json.loads(raw)]
    except (ValueError, KeyError, TypeError):
        raise LedgerError("auditctl gave an answer that does not fit") from None
    found = []
    for row in rows:
        try:  # anyone may add an event of this type
            line(row), row["what"].get, row["raised_by"]["agent"], row["raised_by"]["session"]
            found.append((text.parse_time(row["at"]), str(row["record"]), row))
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
    return [row for *_, row in sorted(found, key=lambda one: one[:2])]


# What is recorded

def _size(value: Any) -> int:
    return len(json.dumps(value))


def _tidy(value: Any) -> Any:
    """Foreign text without what looks like a secret, and not too long."""
    if isinstance(value, dict):
        # The name says as much about a value as the value itself.
        return {_tidy(k): _tidy(v) if not isinstance(v, str) or shell.mask(f"{k}={v}") == f"{k}={v}" else shell.MASK
                for k, v in value.items()}
    if isinstance(value, list):
        return [_tidy(v) for v in value]
    return text.clip(shell.mask(text.clean(value)), 300) if isinstance(value, str) else value


def _commands(entry: Entry, numbers: list[int]) -> dict[str, Any]:
    """As the author wrote them, not with the values that the user or an output filled in."""
    found, room = [_tidy(command) for number, command in entry.commands if number in numbers], COMMANDS
    kept = []
    for command in found:
        room -= _size(command)
        if room < 0:
            break
        kept.append(command)
    return {"commands": kept, **({"commands_left_out": len(found) - len(kept)} if len(kept) < len(found) else {})}


def _reduced(row: dict[str, Any]) -> dict[str, Any]:
    """The event without its details, for one that is too big."""
    return {**row, "title": text.clip(row["title"], 100), "what": {"left_out": "the details did not fit"}}


def _what(entry: Entry, kind: str, note: str, facts: dict[str, Any]) -> dict[str, Any]:
    what: dict[str, Any] = {}
    if kind == "decided":
        chosen = note.partition("\n")[0].removeprefix("Decision: ")
        label = next((text.clean(o["label"]) for o in entry.options if text.clean(o["label"]) == chosen), "")
        what["decision"] = _tidy(label) or "in the user's own words"
    if kind == "settled":
        what["settled_when"] = _tidy([settled._describe(row) for row in settled.conditions(entry)])
    if entry.action and (facts.get("how") == "action" or kind in ("done", "failed") and note.startswith("Done from the list")):
        what["action"] = _tidy(entry.action)
    if facts.get("source"):
        what["action_source"] = facts["source"]
    if facts.get("ran"):
        what |= _commands(entry, facts["ran"])
    if facts.get("how") == "session" and entry.open:
        what |= _commands(entry, [0])
    for name in ("how", "status", "steps", "ran", "skipped", "failed", "at"):
        if name in facts:
            what[{"status": "exit_status", "ran": "steps_run", "skipped": "steps_skipped",
                  "failed": "steps_failed"}.get(name, name)] = facts[name]
    return what


def _checked(kind: str, note: str, facts: dict[str, Any]) -> str:
    """`passed`, `failed`, `no`, `no clear answer`, `nothing to check`, or `not known` for what an older version recorded."""
    if kind not in ("done", "settled", "failed"):
        return "nothing to check"
    if facts.get("checked"):
        return str(facts["checked"])
    if kind == "settled" or note.startswith(("Done from the list, and checked", "Done by hand, and checked", "Already ")):
        return "passed"
    return "no" if note.endswith("not checked.") else "not known"


class Pass(NamedTuple):
    rows: list[dict[str, Any]]
    seen: datetime | None  # the newest change that was read, by the server's clock
    unread: list[str]  # entries whose history could not be told


def _closed_at(snapshot: dict[str, Any], events: list[dict[str, Any]]) -> str:
    """When it was closed. The request itself may have changed later, for example when it was attested."""
    for actions in (("performed-reported", "declined"), ("step-progress",)):
        for event in reversed(events):
            if event["action"] in actions and (actions[0] != "step-progress"
                                               or (event.get("details") or {}).get("step_id") == "skip"):
                return str(event["recorded_at"])
    return str(snapshot["updated_at"])


def outcomes(store: Store, since: datetime) -> Pass:
    """Everything that came of an entry since then, oldest first. One odd entry does not stop the others."""
    rows: list[dict[str, Any]] = []
    seen, unread = None, []
    for snapshot in store.closed(since, "open", *CLOSED):
        changed = text.parse_time(snapshot["updated_at"])
        seen = max(seen or changed, changed)
        entry = from_snapshot(snapshot)
        if entry is None or snapshot["revision"] == 1:
            continue
        try:
            rows += _of(store, entry, snapshot, since)
        except StoreError:
            raise
        except Exception:  # noqa: BLE001 - anyone may have written its history
            unread.append(entry.key)
    return Pass(sorted(rows, key=lambda m: text.parse_time(m["at"])), seen, unread)


def _of(store: Store, entry: Entry, snapshot: dict[str, Any], since: datetime) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []

    def add(record: str, kind: str, at: str, note: str, by: dict[str, str],
            facts: dict[str, Any], **more: Any) -> None:
        if text.parse_time(at) < since:
            return
        raised = entry.author.get("added") or {
            "agent": "an agent", "session": ", ".join(sorted({d["session_id"] for d in snapshot["dependants"]})[:3])}
        if "step" in more:  # a step that went wrong was judged by the user or its exit status, not by a check
            facts = {"checked": "no"}
        found.append({
            "record": record, "entry": entry.key, "title": _tidy(entry.title), "kind": entry.kind, "outcome": kind,
            "at": text.stamp(text.parse_time(at)), "settled_by": {k: v for k, v in by.items() if v},
            "raised_by": {k: raised[k] for k in ("agent", "session")}, "what": {**_what(entry, kind, note, facts), **more},
            "checked": _checked(kind, note, facts), "read_more": f"agentops todo show {entry.key}"})

    events = store._events(snapshot["request_id"])
    for event in events:
        details = event.get("details") or {}
        raw = str(details.get("note", ""))
        note, by = origin.unsign(raw)
        step, status = details.get("step_id"), details.get("status")
        record, at = f"{snapshot['request_id']}:{event['revision']}", str(event["recorded_at"])
        failed = screen.FAILED_STEP.match(note) if step == "ask" and status == "blocked" else None
        if event.get("action") == "deferred":
            # Who did it is not kept, but only the user's list offers it.
            add(record, "later", at, "", {"who": origin.USER}, {}, until=str((details.get("trigger") or {}).get("until", "")))
        elif step == "do" and status == "blocked" and by["who"] == origin.USER:
            add(record, "partly" if note.startswith(PARTLY) else "failed", at, note, by, origin.facts(raw))
        elif failed:
            code = screen.STATUS.search(note.partition("\n")[0])
            add(record, "failed", at, note, by, {}, step=int(failed[1]), **_commands(entry, [int(failed[1])]),
                **({"exit_status": int(code[1])} if code else {}))
        elif delegation(event):
            add(record, "delegated", at, note, by, {})
    end = store.ending(snapshot)
    if end["state"] != "open" and "replaced by a corrected version" not in end["note"]:
        taken = end["kind"] == "delegated"  # and `by` is then who left it
        add(f"{snapshot['request_id']}:end", "taken" if taken else end["kind"], _closed_at(snapshot, events), end["note"],
            {"who": origin.AUTHOR} if taken else end["by"], end.get("facts", {}))
    return found


def line(row: dict[str, Any]) -> str:
    who = {origin.USER: "the user", origin.AUTHOR: "its author", origin.PROGRAM: "a program"}.get(
        row["settled_by"].get("who", ""), "someone not known")
    if row["settled_by"].get("agent_above"):
        who = f"someone in the user's list, under a process of {row['settled_by']['agent_above']}"
    checked = {"passed": ", checked", "no": ", not checked", "failed": ", the check failed", "nothing to check": ""}.get(
        row["checked"], f", check: {row['checked']}")
    return f"{OUTCOMES.get(row['outcome'], row['outcome'])}: {row['title']} ({row['entry']}), by {who}{checked}"


# Recording

def _alone(place: Path, wait: bool) -> TextIO | None:
    """The lock, or None if someone else has it."""
    handle = place.open("w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        return handle
    except BlockingIOError:
        handle.close()
        return None


def _add(place: Path, row: dict[str, Any]) -> None:
    _auditctl(place, "add", "--type", TYPE, "--source", SOURCE, "--actor", SOURCE, "--summary", line(row),
              "--metadata", json.dumps(row))


def record(store: Store, config: Config) -> int:
    """Bring the ledger up to date; how many events were added. Raises LedgerError or StoreError, and then the next
    pass starts at the same place. While one pass works only one other waits; it will also see what later ones came for."""
    place = folder(config)
    program()
    store.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    work, turn = store.state_dir / "ledger.lock", store.state_dir / "ledger.next"
    lock = _alone(work, False)
    if lock is None:
        waiting = _alone(turn, False)
        if waiting is None:
            return 0
        with waiting:
            lock = _alone(work, True)
    assert lock is not None
    with lock:
        kept = store.state_dir / "ledger.json"
        try:
            doc = json.loads(kept.read_text(encoding="utf-8"))
            since = text.parse_time(doc["complete_until"]) - MARGIN if doc["ledger"] == str(place) else text.now() - FIRST
        except (OSError, ValueError, KeyError, TypeError):
            since = text.now() - FIRST
        (rows, seen, unread), added, refused = outcomes(store, since), 0, 0
        if rows:
            known = {row["record"] for row in events(config)}
            for row in rows:
                if row["record"] in known:
                    continue
                known.add(row["record"])  # an entry that closes during the reading is read twice, open and closed
                try:
                    try:
                        _add(place, row if _size(row) <= MOST else _reduced(row))
                    except TooBig:
                        _add(place, _reduced(row))
                    added += 1
                except Refused:  # it is left for the next pass, and the others can still be recorded
                    refused += 1
        if refused or unread:
            raise LedgerError(f"{added} added, but " + " and ".join(filter(None, [
                f"auditctl refused {refused}" if refused else "",
                f"the history of {', '.join(unread[:5])} cannot be read" if unread else ""])))
        if seen:  # the earlier of the two clocks, so that a wrong one leaves nothing out; reading more again does no harm
            store._save(kept, {"ledger": str(place), "complete_until": text.stamp(min(seen, text.now()))})
        return added


def in_background(agentops: Path) -> Callable[[], None]:
    """Start a pass that nobody waits for. Whatever goes wrong with it, the hourly sweep or the next one makes up for it."""
    def start() -> None:
        try:
            subprocess.Popen([str(agentops), "todo", "log", "--record"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True, cwd="/")
        except OSError:
            pass
    return start


def told(rows: list[dict[str, Any]], width: int) -> list[str]:
    """For reading: newest first."""
    lines: list[str] = []
    for row in reversed(rows):
        what = row["what"]
        lines += text.quote(f"{text.parse_time(row['at']).astimezone():%Y-%m-%d %H:%M}  {line(row)}", width)
        more = [f"decision: {what['decision']}" if "decision" in what else "",
                f"action: {what['action']['id']} of {what['action']['repo']}" if "action" in what else "",
                *(f"ran: {command}" for command in what.get("commands", []) if "step" not in what),
                f"and {what['commands_left_out']} more commands" if "commands_left_out" in what else "",
                what.get("left_out", ""),
                f"step {what['step']}: {' '.join(what['commands']) or 'it has no command'}" if "step" in what else "",
                f"exit status {what['exit_status']}" if "exit_status" in what else "",
                f"until {what['until']}" if "until" in what else "",
                *(f"{name.replace('_', ' ')}: {', '.join(map(str, what[name]))}" for name in ("steps_skipped", "steps_failed")
                  if name in what),
                f"settled when {'; '.join(what['settled_when'])}" if what.get("settled_when") else "",
                f"raised by {row['raised_by']['agent']}, session {row['raised_by']['session']}"]
        lines += [*(part for value in more if value for part in text.quote(value, width)), ""]
    return [*lines, "What was typed or printed is not kept here: agentops todo show NAME"] if lines else []
