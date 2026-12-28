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
import subprocess
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from . import origin, screen, settled, shell, text
from .actions import Config
from .entry import PARTLY, Entry, from_snapshot
from .store import Store, delegation

TYPE, SOURCE = "todo.outcome", "agentops-todo"
CLOSED = ("reported-performed", "verifying", "resolved", "declined", "withdrawn", "superseded")
FIRST = timedelta(days=30)  # how far the first pass looks back
MARGIN = timedelta(hours=1)  # the clocks of the server and of this machine may differ
OUTCOMES = {"done": "done", "decided": "decided", "settled": "settled by a program", "dropped": "dropped",
            "withdrawn": "withdrawn", "delegated": "left to its author", "taken": "taken by its author", "partly": "partly done", "failed": "failed",
            "later": "put off"}


class LedgerError(RuntimeError):
    """Why nothing can be recorded or read now, in words for the reader."""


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
        raise LedgerError(f"auditctl refused: {text.clip(text.clean(done.stderr.strip()), 200)}")
    return done.stdout


def events(config: Config, since: datetime) -> list[dict[str, Any]]:
    """What is recorded, oldest first."""
    raw = _auditctl(folder(config), "list", "--type", TYPE, "--source", SOURCE, "--since",
                    since.strftime("%Y-%m-%dT%H:%M:%SZ"), "--limit", "1000000", "--json")
    try:
        found = [row["metadata"] for row in json.loads(raw)]
        return sorted((m for m in found if isinstance(m.get("record"), str)), key=lambda m: text.parse_time(m["at"]))
    except (ValueError, KeyError, TypeError, AttributeError):
        raise LedgerError("auditctl gave an answer that does not fit") from None


# What is recorded

def _commands(entry: Entry, numbers: list[int]) -> list[str]:
    """As the author wrote them, not with the values that the user or an output filled in."""
    return [text.clip(shell.mask(text.clean(command)), 300) for number, command in entry.commands if number in numbers]


def _what(entry: Entry, kind: str, note: str, facts: dict[str, Any]) -> dict[str, Any]:
    what: dict[str, Any] = {}
    if kind == "decided":
        chosen = note.partition("\n")[0].removeprefix("Decision: ")
        label = next((text.clean(o["label"]) for o in entry.options if text.clean(o["label"]) == chosen), "")
        what["decision"] = label or "in the user's own words"
    if kind == "settled":
        what["settled_when"] = [settled._describe(row) for row in settled.conditions(entry)]
    if entry.action and (facts.get("how") == "action" or kind in ("done", "failed") and note.startswith("Done from the list")):
        what["action"] = entry.action
    if facts.get("source"):
        what["action_source"] = facts["source"]
    if facts.get("ran"):
        what["commands"] = _commands(entry, facts["ran"])
    if facts.get("how") == "session" and entry.open:
        what["commands"] = _commands(entry, [0])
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


def outcomes(store: Store, since: datetime) -> list[dict[str, Any]]:
    """Everything that came of an entry since then, oldest first."""
    found: list[dict[str, Any]] = []

    def add(entry: Entry, snapshot: dict[str, Any], record: str, kind: str, at: str, note: str, by: dict[str, str],
            facts: dict[str, Any], **more: Any) -> None:
        if text.parse_time(at) < since:
            return
        raised = entry.author.get("added") or {
            "agent": "an agent", "session": ", ".join(sorted({d["session_id"] for d in snapshot["dependants"]})[:3])}
        if "step" in more:  # a step that went wrong was judged by the user or its exit status, not by a check
            facts = {"checked": "no"}
        found.append({
            "record": record, "entry": entry.key, "title": text.clean(entry.title), "kind": entry.kind, "outcome": kind,
            "at": text.stamp(text.parse_time(at)), "settled_by": {k: v for k, v in by.items() if v},
            "raised_by": {k: raised[k] for k in ("agent", "session")}, "what": {**_what(entry, kind, note, facts), **more},
            "checked": _checked(kind, note, facts), "read_more": f"agentops todo show {entry.key}"})

    for snapshot in store.closed(since, "open", *CLOSED):
        entry = from_snapshot(snapshot)
        if entry is None or snapshot["revision"] == 1:
            continue
        for event in store._events(snapshot["request_id"]):
            details = event.get("details") or {}
            raw = str(details.get("note", ""))
            note, by = origin.unsign(raw)
            step, status = details.get("step_id"), details.get("status")
            record, at = f"{snapshot['request_id']}:{event['revision']}", str(event["recorded_at"])
            failed = screen.FAILED_STEP.match(note) if step == "ask" and status == "blocked" else None
            if event.get("action") == "deferred":
                # Who did it is not kept, but only the user's list offers it.
                add(entry, snapshot, record, "later", at, "", {"who": origin.USER}, {},
                    until=str((details.get("trigger") or {}).get("until", "")))
            elif step == "do" and status == "blocked" and by["who"] == origin.USER:
                add(entry, snapshot, record, "partly" if note.startswith(PARTLY) else "failed", at, note, by, origin.facts(raw))
            elif failed:
                code = screen.STATUS.search(note.partition("\n")[0])
                add(entry, snapshot, record, "failed", at, note, by, {},
                    step=int(failed[1]), commands=_commands(entry, [int(failed[1])]),
                    **({"exit_status": int(code[1])} if code else {}))
            elif delegation(event):
                add(entry, snapshot, record, "delegated", at, note, by, {})
        end = store.ending(snapshot)
        if end["state"] == "open" or "replaced by a corrected version" in end["note"]:
            continue
        taken = end["kind"] == "delegated"  # and `by` is then who left it
        add(entry, snapshot, f"{snapshot['request_id']}:end", "taken" if taken else end["kind"], end["at"], end["note"],
            {"who": origin.AUTHOR} if taken else end["by"], end.get("facts", {}))
    return sorted(found, key=lambda m: text.parse_time(m["at"]))


def line(row: dict[str, Any]) -> str:
    who = {origin.USER: "the user", origin.AUTHOR: "its author", origin.PROGRAM: "a program"}.get(
        row["settled_by"].get("who", ""), "someone not known")
    if row["settled_by"].get("agent_above"):
        who = f"someone in the user's list, under a process of {row['settled_by']['agent_above']}"
    checked = {"passed": ", checked", "no": ", not checked", "failed": ", the check failed", "nothing to check": ""}.get(
        row["checked"], f", check: {row['checked']}")
    return f"{OUTCOMES.get(row['outcome'], row['outcome'])}: {row['title']} ({row['entry']}), by {who}{checked}"


# Recording

def record(store: Store, config: Config) -> int:
    """Bring the ledger up to date; how many events were added. Raises LedgerError or StoreError, and then the next
    pass starts at the same place."""
    place = folder(config)
    program()
    store.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (store.state_dir / "ledger.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        kept, now = store.state_dir / "ledger.json", text.now()
        try:
            doc = json.loads(kept.read_text(encoding="utf-8"))
            since = text.parse_time(doc["complete_until"]) - MARGIN if doc["ledger"] == str(place) else now - FIRST
        except (OSError, ValueError, KeyError, TypeError):
            since = now - FIRST
        rows, added = outcomes(store, since), 0
        if rows:
            # An event is recorded after it happened, so those from then on hold every one of these.
            known = {row["record"] for row in events(config, since - MARGIN)}
            for row in rows:
                if row["record"] not in known:
                    _auditctl(place, "add", "--type", TYPE, "--source", SOURCE, "--actor", SOURCE, "--summary", line(row),
                              "--metadata", json.dumps(row, ensure_ascii=False))
                    added += 1
        store._save(kept, {"ledger": str(place), "complete_until": text.stamp(now)})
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
                f"step {what['step']}: {' '.join(what['commands']) or 'it has no command'}" if "step" in what else "",
                f"exit status {what['exit_status']}" if "exit_status" in what else "",
                f"until {what['until']}" if "until" in what else "",
                *(f"{name.replace('_', ' ')}: {', '.join(map(str, what[name]))}" for name in ("steps_skipped", "steps_failed")
                  if name in what),
                f"settled when {'; '.join(what['settled_when'])}" if what.get("settled_when") else "",
                f"raised by {row['raised_by']['agent']}, session {row['raised_by']['session']}"]
        lines += [*(part for value in more if value for part in text.quote(value, width)), ""]
    return [*lines, "What was typed or printed is not kept here: agentops todo show NAME"] if lines else []
