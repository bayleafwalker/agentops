"""One entry of the list: its rules, and how it is written into an operator request.

The owner (Sprintctl) keeps a closed `operator-request/v1` packet. An entry uses its
fields as they are meant (reason, preconditions, verification, recovery) and keeps the
few extra facts as JSON in the `do` step. Three kinds of step carry the history:
`do` (attempts, and what is left when only a part was done), `ask` (questions) and `skip` (not going to be done).
"""
from __future__ import annotations

import difflib
import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from . import origin, question, settled, shell, text, turn

VERSION = "agentops-todo/1"
KINDS = {"hands": "perform", "sign": "authorize", "decide": "decide", "sign-in": "perform", "look": "perform",
         "session": "perform"}
KEY = re.compile(r"[a-z0-9](?:[a-z0-9-]{1,58})[a-z0-9]")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
ACTION_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
MAX_CHECK_AGE = timedelta(days=7)
VARIABLE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
STEP_LIMITS = {"expect": 400, "expect_match": 200, "if_wrong": 400}
_USUAL = dict.fromkeys(("USER", "LOGNAME", "LANG", "TERM", "TMPDIR", "EDITOR", "SSH_AUTH_SOCK", "XDG_RUNTIME_DIR",
                        "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"), "")
_NOTHING = "See step do."
PARTLY = "Partly done. "
LEFT = "Left to do: "
NOT_CHECKED = "Its author raised it and checked nothing."
NO_WAY_BACK = "The entry itself changes nothing."
_RUN_MARK = "\n$ "
_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
QUICK = 10  # minutes
_PLACEHOLDER = re.compile(r"\s*<[^<>]+>\s*")
_FIELDS = {
    "key", "title", "why", "kind", "minutes", "waiting", "items", "by", "where", "action", "steps", "options",
    "precondition", "expected", "check", "way_back", "fresh_days", "done_when", "no_routine", "ready", "open",
    # Notes that a prepared file may carry; they are not sent.
    "action_hint", "source",
}


def example(form: str = "steps") -> dict[str, Any]:
    """An entry to fill in. Every `<...>` is refused until its author has replaced it."""
    if form == "session":
        return {"key": "<a-short-name>", "title": "<the subject, in one line>", "kind": "session", "minutes": 45,
                "why": "<why it needs the user and not an agent>", "waiting": "<what waits on this>",
                "ready": "<what to have at hand or read before; or: Nothing>",
                "expected": "<what a good end looks like>",
                "open": "<one command that opens the right agent session or place; leave open out if there is none>",
                "where": {"host": "-", "directory": "-"}}
    doc: dict[str, Any] = {
        "key": "<a-short-name>", "title": "<what to do, in one line>",
        "why": "<why only the user can do this, and what it is for>",
        "kind": "decide" if form == "decide" else "hands", "minutes": 5, "waiting": "<what waits on this>",
        "where": {"host": "-", "directory": "-"},
    }
    if form == "decide":
        doc["options"] = [{"label": "<first choice>", "outcome": "<what happens then>", "recommended": True},
                          {"label": "<second choice>", "outcome": "<what happens then>"}]
    elif form == "action":
        doc["action"] = {"repo": "<repository>", "id": "<action>", "params": {}}
    else:
        doc["steps"] = [{"say": "<what to do first>", "run": "<its command; leave run out if there is none>",
                         "expect": "<what the user sees when it worked>", "if_wrong": "<when to stop, and what to do then>"},
                        {"say": "<what to do next>"}]
    return {**doc, "precondition": {"check": "<what you checked to know that it is still needed>",
                                    "result": "<what you found>", "checked_at": "<when, as 2026-05-01T09:00:00Z>"},
            "done_when": {"action_check": True} if form == "action" else
                         {"cannot_check": "<why no program can tell; or use another form, see the guide>"},
            **({} if form == "decide" else
               {"no_routine": "<where you looked for a timer, backup or other routine that already does this>"}),
            "expected": "<what the user sees when it worked>",
            "way_back": "<how to undo it, or that it cannot be undone>"}


def alike(word: str, known: Any) -> str:
    """` (did you mean ...?)` for a word that is nearly a known one."""
    near = difflib.get_close_matches(word, sorted(known), 1, 0.6)
    return f" (did you mean {near[0]}?)" if near else ""


class EntryError(ValueError):
    """Every reason why an entry is refused, in words its author can act on."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


@dataclass
class Entry:
    key: str
    title: str
    why: str
    kind: str
    minutes: int
    waiting: str
    where: dict[str, str]
    precondition: dict[str, str]
    expected: str
    way_back: str
    items: list[int] = field(default_factory=list)
    by: str = ""
    action: dict[str, Any] | None = None
    steps: list[dict[str, str]] = field(default_factory=list)
    options: list[dict[str, Any]] = field(default_factory=list)
    check: str = ""
    fresh_days: int = 14
    done_when: list[dict[str, Any]] = field(default_factory=list)
    no_routine: str = ""
    ready: str = ""  # for a session: what to have at hand
    open: str = ""  # for a session: the command that opens the right place
    again: str = ""
    answers: list[dict[str, Any]] = field(default_factory=list)
    # From the owner's record, not from the author:
    doubt: dict[str, str] | None = None  # why it may no longer be needed, and when that was seen
    author: dict[str, dict[str, str]] = field(default_factory=dict)  # who `added` and last `changed` it, by their own word
    blanks: list[str] = field(default_factory=list)  # fields that hold only `<...>`, in a stored entry
    kept: bool = False  # the user brought it back, so no program takes it off again
    adopts: str = ""  # the request of another tool that this entry stands for
    adopts_title: str = ""  # as that tool calls it
    request_id: str = ""
    revision: int = 0
    state: str = "open"
    stale: bool = False
    created: datetime | None = None
    links: list[dict[str, Any]] = field(default_factory=list)
    questions: list[dict[str, Any]] = field(default_factory=list)
    asked: dict[str, Any] | None = None  # who has the open question, or why it waits; see question.py
    later: str = ""
    failed: dict[str, str] | None = None
    at_step: int = 0  # how many steps are behind the user, kept on this machine
    delegated: dict[str, Any] | None = None  # what the user said when leaving it to its author, who has not taken it
    skip_status: str = ""
    begun: bool = False  # whether the user has begun with its steps; also true when back at the first one
    number: int = 0  # its place in the list on the screen, kept while that list is open
    started: str = ""  # when an attempt began that has no result yet
    do_status: str = ""
    left: dict[str, Any] | None = None  # what the user said is left, when only a part was done

    @property
    def commands(self) -> list[tuple[int, str]]:
        """The commands to use, each with the number of its step; the one that opens a session has 0."""
        return ([(0, self.open)] if self.open else []) + [
            (number, step["run"]) for number, step in enumerate(self.steps, 1) if step.get("run")]

    @property
    def open_question(self) -> dict[str, Any] | None:
        if not self.questions:
            return None
        last = self.questions[-1]
        return None if any(a["to"] == last["revision"] for a in self.answers) else last

    def score(self, at: datetime) -> float:
        """Most useful first: what it frees and how cheap it is; age only breaks near-ties."""
        value = 4.0 * min(max(len(self.items), 1), 5)
        value += 3 if self.minutes <= 5 else 2 if self.minutes <= 15 else 1 if self.minutes <= 30 else 0
        if self.by:
            left = (datetime.fromisoformat(self.by).date() - at.astimezone().date()).days
            value += 12 if left <= 1 else 8 if left <= 3 else 4 if left <= 7 else 0
        if self.questions and not self.open_question:
            value += 3
        if self.stale:
            value -= 2
        if self.created:
            value += min((at - self.created).total_seconds() / 86400 / 14, 1.5)
        return value


def from_input(doc: Any, *, at: datetime | None = None, stored: bool = False) -> Entry:
    """Check what an author wrote. Refuses anything that would leave the user guessing.

    A `stored` entry may be older than a rule about what must be there.
    """
    at = at or text.now()
    problems: list[str] = []
    if not isinstance(doc, dict):
        raise EntryError(["the entry must be a JSON object"])
    blanks: list[str] = []
    sitting = doc.get("kind") == "session"
    if sitting and not stored:  # it may be vague, so only what the user needs to sit down is asked for
        doc = {"where": {"host": "-", "directory": "-"}, "way_back": NO_WAY_BACK, "done_when": {
                   "cannot_check": "Only the user can say when this is finished."},
               "precondition": {"check": NOT_CHECKED, "result": "-", "checked_at": text.stamp(at)}, **doc}
    extra = sorted(str(k) for k in set(doc) - _FIELDS)
    if extra:
        problems.append("unknown fields: " + ", ".join(text.clean(e) + alike(e, _FIELDS) for e in extra))

    def words(source: Any, name: str, limit: int, missing: str = "") -> str:
        value = source.get(name) if isinstance(source, dict) else None
        if not isinstance(value, str) or not value.strip():
            problems.append(missing or f"`{name}` is missing")
            return ""
        if _PLACEHOLDER.fullmatch(value):
            blanks.append(name)
        if _PLACEHOLDER.fullmatch(value) and not stored:
            problems.append(f"`{name}` still holds the text of the example")
        if len(value) > limit:
            problems.append(f"`{name}` is longer than {limit} characters")
        if text.clean(value, multiline=True) != value.replace("\t", " "):
            problems.append(f"`{name}` holds control or invisible characters")
        return value.strip()

    key = words(doc, "key", 60)
    if key and not KEY.fullmatch(key):
        problems.append("`key` must be 3 to 60 of a-z, 0-9 and -")
    title = words(doc, "title", 70)
    if "\n" in title:
        problems.append("`title` must be one line")
    why = words(doc, "why", 300, "`why` is missing: say why only the user can do this and what it is for")
    waiting = words(doc, "waiting", 200, "`waiting` is missing: say what waits on this")
    expected = words(doc, "expected", 1000, "`expected` is missing: say " + (
        "what a good end looks like" if sitting else "what the user sees when it worked"))
    ready = words(doc, "ready", 600, "`ready` is missing: say what the user should have at hand, or: Nothing") if sitting else ""
    opens = words(doc, "open", 1500) if sitting and doc.get("open") else ""
    if sitting:
        if "\n" in opens:
            problems.append("`open` must be one command on one line")
        held = [name for name in ("steps", "action", "options", "check") if doc.get(name)]
        if held:
            problems.append(f"a session has no {' or '.join(f'`{name}`' for name in held)}: put what to prepare in `ready`, and the "
                            "one command that opens the right place in `open`")
    elif doc.get("ready") or doc.get("open"):
        problems.append('only an entry of the kind "session" has `ready` and `open`')
    way_back = words(doc, "way_back", 1000,
                     "`way_back` is missing: say how to undo it, or that it cannot be undone")
    kind = doc.get("kind")
    if not isinstance(kind, str) or kind not in KINDS:
        problems.append("`kind` must be one of " + ", ".join(KINDS))
    minutes = doc.get("minutes")
    if type(minutes) is not int or not 1 <= minutes <= 480:
        problems.append("`minutes` must be a whole number from 1 to 480")
    fresh_days = doc.get("fresh_days", 14)
    if type(fresh_days) is not int or not 1 <= fresh_days <= 60:
        problems.append("`fresh_days` must be a whole number from 1 to 60")

    where = doc.get("where")
    if not isinstance(where, dict) or set(where) != {"host", "directory"}:
        problems.append('`where` must be {"host": "-", "directory": "-"} if the step is on a website or on no particular '
                        'machine; if it is on one, name it: {"host": "garden-pi", "directory": "~/beds"}')
        where = {}
    else:
        where = {name: words(where, name, 300) for name in ("host", "directory")}

    precondition = doc.get("precondition")
    if not isinstance(precondition, dict) or set(precondition) != {"check", "result", "checked_at"}:
        problems.append("`precondition` needs check, result and checked_at: check that it is still needed first, then write "
                        '{"check": "Read the soil sensor", "result": "dry", "checked_at": "2026-05-01T09:00:00Z"}')
        precondition = {}
    else:
        precondition = {"check": words(precondition, "check", 500), "result": words(precondition, "result", 500),
                        "checked_at": precondition["checked_at"]}
        try:
            checked = text.parse_time(precondition["checked_at"])
            if not at - MAX_CHECK_AGE <= checked <= at + timedelta(minutes=5):
                problems.append("`precondition.checked_at` must be within the last 7 days: check again")
        except ValueError:
            problems.append("`precondition.checked_at` must be a time with its zone, such as 2026-05-01T09:00:00Z")

    items = doc.get("items", [])
    if (not isinstance(items, list) or len(items) > 32 or len(set(map(str, items))) != len(items)
            or any(type(i) is not int or not 1 <= i < 2 ** 53 for i in items)):
        problems.append("`items` must be a list of distinct tracker item numbers")
        items = []
    by = doc.get("by", "")
    if by != "":
        try:
            if not isinstance(by, str) or not re.fullmatch(r"\d{4}-\d\d-\d\d", by):
                raise ValueError
            datetime.fromisoformat(by)
        except ValueError:
            problems.append("`by` must be a date such as 2026-05-31")
            by = ""

    action = doc.get("action")
    if action is not None:
        if (not isinstance(action, dict) or not {"repo", "id"} <= set(action) <= {"repo", "id", "params"}
                or not isinstance(action["repo"], str) or not NAME.fullmatch(action["repo"])
                or not isinstance(action["id"], str) or not ACTION_ID.fullmatch(action["id"])
                or not isinstance(action.get("params", {}), dict)
                or any(type(v) not in (str, int) for v in action.get("params", {}).values())):
            problems.append("`action` must be {repo, id, params}: the name of a reviewed action, never a command")
            action = None
        else:
            action = {"repo": action["repo"], "id": action["id"], "params": dict(action.get("params", {}))}

    steps = _rows(doc.get("steps", []), "steps", {"say"}, {"run", "expect", "expect_match", "if_wrong", "gives"}, 24,
                  problems, words)
    options = _rows(doc.get("options", []), "options", {"label", "outcome"}, {"recommended"}, 6, problems, words)
    if kind == "decide":
        # A list that was refused above already has its reason.
        if (options or not doc.get("options")) and (len(options) < 2 or sum(bool(o.get("recommended")) for o in options) != 1):
            problems.append("a decision needs 2 to 6 `options` with their outcome, exactly one recommended")
        if action:
            problems.append("a decision cannot have an `action`")
    elif options:
        problems.append("only a decision has `options`")
    elif not doc.get("action") and not doc.get("steps") and not sitting:
        problems.append("give a reviewed `action` or the `steps` to do by hand; something to sit down for without steps "
                        "is an entry of the kind \"session\"")
    check = words(doc, "check", 1000) if doc.get("check") else ""
    done_when: list[dict[str, Any]] = []
    if "done_when" in doc:
        try:
            done_when = settled.parse(doc["done_when"], has_action=bool(action), stored=stored)
        except ValueError as exc:
            problems.append(f"`done_when` {exc}. Its forms, or a list of them that must all hold: {settled.FORMS}")
    elif not stored:
        problems.append("`done_when` is missing: say how a program can see that this is settled, so that the user does "
                        f"not get it when it is already done. Its forms, or a list of them that must all hold: {settled.FORMS}")
    no_routine = words(doc, "no_routine", 300) if doc.get("no_routine") else ""
    if not no_routine and kind not in ("decide", "session") and not stored:
        problems.append("`no_routine` is missing: look for a timer, backup or other routine that already does this, and "
                        "write what you looked at, such as \"The nightly backup job copies only the photos.\"")
    if problems:
        raise EntryError(problems)
    return Entry(key=key, title=title, why=why, kind=kind, minutes=minutes, waiting=waiting, where=where,
                 precondition=precondition, expected=expected, way_back=way_back, items=items, by=by,
                 action=action, steps=steps, options=options, check=check, fresh_days=fresh_days,
                 done_when=done_when, no_routine=no_routine, ready=ready, open=opens, blanks=list(dict.fromkeys(blanks)))


def _rows(value: Any, name: str, required: set[str], optional: set[str], most: int,
          problems: list[str], words: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list) or len(value) > most:
        problems.append(f"`{name}` must be a list of at most {most}")
        return []
    rows = []
    for number, row in enumerate(value, 1):
        if not isinstance(row, dict) or not required <= set(row) <= required | optional:
            extra = sorted(map(str, set(row) - required - optional)) if isinstance(row, dict) else []
            problems.append(f"each of `{name}` needs {' and '.join(sorted(required))}, and may have "
                            f"{' and '.join(sorted(optional))}; number {number} "
                            + ("has the unknown " + ", ".join(text.clean(e) + alike(e, required | optional) for e in extra)
                               if extra else "is not a JSON object" if not isinstance(row, dict)
                               else "lacks " + " and ".join(sorted(required - set(row)))))
            return []
        clean_row: dict[str, Any] = {}
        for part, item in row.items():
            if part == "recommended":
                clean_row[part] = item is True
            elif part == "gives":
                clean_row[part] = _gives(item, problems, words)
            else:
                clean_row[part] = words(row, part, STEP_LIMITS.get(part, 1500))
        if "run" in clean_row and _RUN_MARK in clean_row["say"] + "\n":
            problems.append(f"`{name}` text looks like a command; put it in `run`")
        rows.append(clean_row)
    return rows


def _gives(value: Any, problems: list[str], words: Any) -> dict[str, str]:
    if not isinstance(value, dict) or set(value) != {"name", "pattern"}:
        problems.append("`gives` needs `name` and `pattern`")
        return {"name": "", "pattern": ""}
    name, pattern = words(value, "name", 40), words(value, "pattern", 200)
    if name and not VARIABLE.fullmatch(name):
        problems.append("the `name` in `gives` must be a variable name such as HASH")
    try:
        re.compile(pattern)
    except re.error as exc:
        problems.append(f"the `pattern` in `gives` is not a pattern: {exc}")
    return {"name": name, "pattern": pattern}


def step_problems(entry: Entry) -> list[str]:
    """Values that nobody supplies. Only for new entries: published ones must stay readable."""
    given: set[str] = set()
    problems = []
    for number, step in enumerate(entry.steps, 1):
        command, carried = step.get("run", ""), ["$" + name for name in sorted(given)]
        for name in shell.missing(command, env=_USUAL, carried=carried):
            if name in carried and not shell.fillable(command, name):
                problems.append(f"step {number} uses {name} in a way that cannot be filled in: write it only as {name} or "
                                f"${{{name[1:]}}}, without a backslash or another variable before it, with a space before "
                                "< or >, and do not use that name for anything else in the command")
            elif not name.startswith("$") and not shell.fillable(command, name):
                problems.append(f"step {number} has {name} where it is not clear what to replace: write <what to fill in> "
                                "there, with a space before < or >")
            elif name.startswith("$") and name not in carried:
                problems.append(f"step {number} uses {name}, but no earlier step `gives` it: name the step that prints it "
                                "(`gives`: name and pattern), set it in the command, or write <what to fill in>")
        if step.get("gives"):
            given.add(step["gives"]["name"])
    return problems


def step_hints(entry: Entry) -> list[str]:
    with_run = [s for s in entry.steps if s.get("run")]
    hints = []
    if any(not s.get("expect") for s in with_run):
        hints.append("some commands have no `expect`: say what the user sees when it worked, and `if_wrong` when to stop")
    if len(with_run) > 4:
        hints.append(f"{len(with_run)} commands are many: one script or one reviewed action is easier to do and to check")
    return hints


def steps_digest(entry: Entry) -> str:
    return hashlib.sha256(json.dumps(entry.steps, sort_keys=True).encode()).hexdigest()


def step_digests(entry: Entry) -> list[str]:
    """One for each step, so that it is known later which of them its author left as they were."""
    return [hashlib.sha256(json.dumps(step, sort_keys=True).encode()).hexdigest()[:32] for step in entry.steps]


def request_id(repo: str, key: str, generation: int) -> str:
    """The stable identity: the same key always meets the same request."""
    number = int.from_bytes(hashlib.sha256(f"agentops-todo/{repo}/{key}/{generation}".encode()).digest(), "big")
    out = ""
    for _ in range(26):
        number, rest = divmod(number, 32)
        out += _CROCKFORD[rest]
    return "req_" + out


def to_packet(entry: Entry) -> dict[str, Any]:
    checked = text.parse_time(entry.precondition["checked_at"])
    meta = {"key": entry.key, "kind": entry.kind, "minutes": entry.minutes, "by": entry.by,
            "action": entry.action, "options": entry.options, "check": entry.check, "again": entry.again,
            "fresh_days": entry.fresh_days}
    for name in ("done_when", "no_routine", "ready", "open", "doubt", "kept", "author", "adopts", "adopts_title"):  # entries without them keep the packet they had
        if getattr(entry, name):
            meta[name] = getattr(entry, name)
    if entry.action:
        params = ", ".join(f"{k}={v}" for k, v in sorted(entry.action["params"].items()))
        instruction = f"Reviewed action {entry.action['id']} of {entry.action['repo']}" + (f" with {params}" if params else "")
    elif entry.kind == "decide":
        instruction = "Choose one: " + " / ".join(o["label"] for o in entry.options)
    elif entry.kind == "session":
        instruction = "Sit down for this."
    else:
        instruction = "Do the listed steps by hand."

    def step(step_id: str, say: str, **over: Any) -> dict[str, Any]:
        return {"step_id": step_id, "instruction": say[:4096], "expected_result": "See step do.",
                "preconditions": [], "verification": "See step do.", "partial_progress": "None.",
                "recovery": "See step do.", **over}

    steps = [step("do", instruction, expected_result=entry.expected, recovery=entry.way_back,
                  preconditions=[entry.precondition["check"], entry.precondition["result"]],
                  verification=entry.check or "The user confirms it.",
                  partial_progress=json.dumps(meta, sort_keys=True, ensure_ascii=False))]
    steps += [step(f"text-{i}", row["say"] + (_RUN_MARK + row["run"] if row.get("run") else ""),
                   expected_result=row.get("expect", _NOTHING), recovery=row.get("if_wrong", _NOTHING),
                   partial_progress=json.dumps({k: row[k] for k in ("expect_match", "gives") if k in row},
                                               sort_keys=True, ensure_ascii=False)
                   if "expect_match" in row or "gives" in row else "None.")
              for i, row in enumerate(entry.steps, 1)]
    steps.append(step("ask", "Ask a question instead of doing it.",
                      **({"verification": json.dumps(entry.asked, sort_keys=True, ensure_ascii=False)} if entry.asked else {}),
                      partial_progress=json.dumps(entry.answers, sort_keys=True, ensure_ascii=False)))
    steps.append(step("skip", "Record that this will not be done."))
    if any(len(s["partial_progress"]) > 4096 for s in steps):
        raise EntryError(["the entry is too long: shorten options, parameters or answers"])
    return {
        "schema": "operator-request/v1", "kind": KINDS[entry.kind],
        "required_outcome": entry.title, "reason": entry.why,
        "execution": {"host": entry.where["host"], "directory": entry.where["directory"],
                      "intended_identity": "the user", "target": entry.key, "inputs": []},
        "procedure": {"version": VERSION, "steps": steps},
        "blocker": {"condition": entry.waiting, "checked_at": text.stamp(checked),
                    "fresh_until": text.stamp(checked + timedelta(days=entry.fresh_days)),
                    "source_revisions": []},
    }


def is_entry(snapshot: dict[str, Any]) -> bool:
    """Whether a request says that it belongs to this list, readable or not."""
    try:
        return bool(snapshot["packet"]["procedure"]["version"] == VERSION)
    except (KeyError, TypeError):
        return False


def from_snapshot(snapshot: dict[str, Any]) -> Entry | None:
    """Read a stored request as an entry; None if it was not written for this list."""
    try:
        packet = snapshot["packet"]
        if not is_entry(snapshot):
            return None
        steps = {s["step_id"]: s for s in packet["procedure"]["steps"]}
        do = steps["do"]
        meta = json.loads(do["partial_progress"])
        answers = json.loads(steps["ask"]["partial_progress"])
        if not isinstance(meta, dict) or not isinstance(answers, list) or not all(
                isinstance(a, dict) and type(a.get("to")) is int and isinstance(a.get("answer"), str)
                and isinstance(a.get("at"), str) for a in answers):
            return None
        rows = []
        for step in packet["procedure"]["steps"]:
            if step["step_id"].startswith("text-"):
                say, _, run = step["instruction"].partition(_RUN_MARK)
                extra = {"expect": step["expected_result"], "if_wrong": step["recovery"]}
                rows.append({"say": say, **({"run": run} if run else {}),
                             **{k: v for k, v in extra.items() if v != _NOTHING},
                             **(json.loads(step["partial_progress"]) if step["partial_progress"] != "None." else {})})
        links = [d for d in snapshot["dependants"] if d["state"] == "active"]
        checked = text.parse_time(packet["blocker"]["checked_at"])
        # The same rules as for a new entry, so a record written past `add` cannot
        # bring text or fields the screen does not expect.
        entry = from_input({
            "key": meta["key"], "title": packet["required_outcome"], "why": packet["reason"], "kind": meta["kind"],
            "minutes": meta["minutes"], "waiting": packet["blocker"]["condition"], "by": meta.get("by", ""),
            "where": {k: packet["execution"][k] for k in ("host", "directory")}, "action": meta.get("action"),
            "steps": rows, "options": meta.get("options", []), "check": meta.get("check", ""),
            "precondition": {"check": do["preconditions"][0], "result": do["preconditions"][1],
                             "checked_at": packet["blocker"]["checked_at"]},
            "expected": do["expected_result"], "way_back": do["recovery"], "fresh_days": meta.get("fresh_days", 14),
            "items": sorted({d["work_item_id"] for d in links}),
            **{k: meta[k] for k in ("done_when", "no_routine", "ready", "open") if meta.get(k)},
        }, at=checked, stored=True)
        if meta.get("doubt"):
            entry.doubt = {"reason": text.clean(meta["doubt"]["reason"])[:600],
                           "at": text.stamp(text.parse_time(meta["doubt"]["at"]))}
        entry.kept = meta.get("kept") is True
        entry.adopts = text.clean(str(meta.get("adopts") or ""))[:200]
        entry.adopts_title = text.clean(str(meta.get("adopts_title") or ""))[:300]
        entry.author = _author(meta.get("author"))
        entry.again = text.clean(meta.get("again", ""))[:300]
        entry.answers = [{"to": a["to"], "answer": a["answer"], "at": a["at"]} for a in answers]
        if steps["ask"]["verification"].startswith("{"):
            entry.asked = question.read(_object(steps["ask"]["verification"]))
        entry.request_id, entry.revision = snapshot["request_id"], snapshot["revision"]
        entry.state, entry.links = snapshot["state"], links
        entry.created = text.parse_time(snapshot["created_at"])
        entry.stale = snapshot["freshness"] != "current" or any(d["source_changed"] for d in links)
        return entry
    except Exception:  # anyone may have written it; one bad record must not stop the list
        return None


def _object(value: str) -> Any:
    try:
        return json.loads(value)
    except (ValueError, RecursionError):
        return None


def _author(value: Any) -> dict[str, dict[str, str]]:
    """Who says to have added and changed it. Anything odd is left out: it must not hide the entry."""
    found: dict[str, dict[str, str]] = {}
    for part in ("added", "changed"):
        try:
            row = value[part]
            found[part] = {**{k: text.clean(row[k])[:64] for k in ("agent", "session")},
                           "at": text.stamp(text.parse_time(row["at"]))}
        except (KeyError, TypeError, ValueError, OverflowError):
            pass
    return found


def add_history(entry: Entry, events: list[dict[str, Any]], review: str, deferral: dict[str, Any] | None) -> None:
    """Questions, the last failed attempt and `later`, from the owner's events."""
    for event in events:
        details = event.get("details") or {}
        if event.get("action") != "step-progress":
            continue
        note, by = origin.unsign(str(details.get("note", "")))
        if details.get("step_id") == "ask" and details.get("status") == "blocked":
            text.parse_time(event["recorded_at"])
            entry.questions.append({"revision": event["revision"], "question": note, "at": event["recorded_at"], "by": by})
        elif details.get("step_id") == "do":
            text.parse_time(event["recorded_at"])
            entry.do_status = str(details.get("status"))
            entry.started = event["recorded_at"] if details.get("status") == "in-progress" else ""
            tried = ({"note": note, "at": event["recorded_at"], "by": by}
                     if details.get("status") in ("blocked", "uncertain") else None)
            partly = bool(tried) and note.startswith(PARTLY)
            # What is left stays known while the user goes on with it.
            entry.left = tried if partly else entry.left
            entry.failed = None if partly else tried
    if review == "deferred":
        entry.later = str((deferral or {}).get("until", ""))
        text.parse_time(entry.later)


_TASK = (
    "key", "title", "why", "waiting", "ready", "kind", "where", "action", "steps", "options", "open", "check", "expected", "way_back")


def same_task(one: Entry, other: Entry) -> bool:
    """Whether the user would read the same thing to do: not who asked, answered or confirmed it since."""
    return all(getattr(one, name) == getattr(other, name) for name in _TASK)


def task_digest(entry: Entry) -> str:
    """The same for a version that is not at hand any more."""
    return hashlib.sha256(json.dumps([getattr(entry, name) for name in _TASK], sort_keys=True).encode()).hexdigest()


def as_json(entry: Entry) -> dict[str, Any]:
    """For programs: the same facts as on the screen, cleaned the same way."""
    def tidy(value: Any) -> Any:
        if isinstance(value, str):
            return text.clean(value, multiline=True)
        if isinstance(value, dict):
            return {text.clean(k): tidy(v) for k, v in value.items()}
        if isinstance(value, list):
            return [tidy(v) for v in value]
        return value

    asked, move = question.status(entry), turn.of(entry)
    return tidy({
        "turn": move.who, "turn_why": move.words or None, "turn_until": move.until or None, "stands_for": {"request": entry.adopts, "title": entry.adopts_title} if entry.adopts else None,
        "key": entry.key, "title": entry.title, "why": entry.why, "kind": entry.kind, "minutes": entry.minutes,
        "waiting": entry.waiting, "waiting_items": entry.items, "by": entry.by or None,
        "since": text.stamp(entry.created) if entry.created else None, "state": entry.state,
        "may_be_outdated": entry.stale, "later_until": entry.later or None, "where": entry.where,
        "action": entry.action, "steps": entry.steps, "steps_reviewed": False if entry.steps else None,
        "options": entry.options, "precondition": entry.precondition, "expected": entry.expected,
        "way_back": entry.way_back, "again": entry.again or None, "done_when": entry.done_when or None,
        "no_routine": entry.no_routine or None, "ready": entry.ready or None, "open": entry.open or None,
        "partly_done": entry.left and {k: entry.left[k] for k in ("note", "at")}, "doubt": entry.doubt, "brought_back": entry.kept,
        "left_blank": entry.blanks or None,
        "review_by": text.stamp(settled.review_by(entry)),
        "questions": [{"question": q["question"], "at": q["at"],
                       "answer": next((a["answer"] for a in entry.answers if a["to"] == q["revision"]), None)}
                      for q in entry.questions],
        "waiting_for_answer": bool(entry.open_question),
        "question": asked and {"status": asked.state, "words": asked.words, "with": asked.who or None, "since": asked.since or None,
                               "until": asked.until or None, "why": asked.why or None},
        "last_attempt_failed": entry.failed and {k: entry.failed[k] for k in ("note", "at")},
        "put_here_by": {"own_word": True, **entry.author, "sessions": sorted({d["session_id"] for d in entry.links})},
        "next_step": entry.at_step + 1 if entry.at_step else None,
        "started_without_result": entry.started or None,
        "left_to_author": entry.delegated,
    })
