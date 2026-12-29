"""What an answerer gives back, and what of it may reach the user.

The question, the output in it and the files of a repository may hold text that steers a model. So nothing here
trusts the model: a command has a field of its own, passes the checks of a new entry, is shown whole and as not
reviewed, and what makes it doubtful is said beside it by this program.
"""
from __future__ import annotations

import dataclasses
import re
from typing import Any

from operator_requests import RequestClientError, _check_content

from . import entry as entries
from . import faults, shell, text
from .question import CORRECTED
from .entry import Entry, EntryError

LIMITS = {"do": 300, "command": 700, "see": 300, "different": 300, "because": 400, "cannot": 300}
SCHEMA = {"type": "object", "additionalProperties": False, "required": [*LIMITS, "steps"], "properties": {
    **{name: {"type": "string"} for name in LIMITS},
    "steps": {"type": "array", "maxItems": 24, "items": {
        "type": "object", "additionalProperties": False, "required": ["say", "run", "expect", "if_wrong"],
        "properties": {name: {"type": "string"} for name in ("say", "run", "expect", "if_wrong")}}}}}
NOT_REVIEWED = "(NOT REVIEWED: an agent wrote this command and did not run it.)"

_UNSEEN = re.compile(r"\|\s*(?:sudo\s+)?(?:\S*/)?(?:env\s+)?(?:ba|z|da|fi)?sh\b|\|\s*(?:sudo\s+)?(?:\S*/)?(?:python|perl|ruby|node)[\d.]*\b"
                     r"|(?:<\(|\$\(|`)\s*(?:curl|wget|base64)\b|\beval\b|base64\s+(?:-d|-D|--decode)|/dev/(?:tcp|udp)/")
_HARM = ((re.compile(r"\brm\s|\bshred\b|\bunlink\b|--delete\b|\bdelete\b|\bdestroy\b|\bprune\b|\bpurge\b|\bdrop\b", re.I), "deletes something"),
         (re.compile(r"\bmkfs|\bdd\s|\bwipefs\b|\bparted\b|>\s*/dev/(?!null)"), "writes to a disk directly"),
         (re.compile(r"\bsudo\b|\bdoas\b|\bsu\s"), "runs with full rights"),
         (re.compile(r"--force\b|\s-f\b|--hard\b|--no-verify\b"), "skips a safety check or overwrites"),
         (re.compile(r"\bchmod\b|\bchown\b|authorized_keys|\bvisudo\b|\bsetfacl\b"), "changes who may do what"),
         (re.compile(r"\.ssh\b|\.gnupg\b|\.env\b|credentials|\bprintenv\b|\bage\.key\b|secret", re.I), "touches secrets"))
_HOST = re.compile(r"\w+://([^/\s\"':]+)|(?<![\w.-])[\w.-]+@([\w.-]+)|\b(www\.[\w.-]+)")
_IN_WORDS = re.compile(r"(?m)^\s*[$#>]\s+\S|```")


class Refused(ValueError):
    """The answer does not go to the user. The words are for the next attempt."""


def _known(entry: Entry) -> str:
    doc = entries.as_json(entry)
    for name in ("questions", "question", "last_attempt_failed", "partly_done", "left_to_author", "doubt"):
        doc.pop(name, None)
    return str(doc)


def cautions(entry: Entry, command: str, told: str = "") -> list[str]:
    """What a reader should know before running it, found by this program and not by the model."""
    known, asked = _known(entry), "\n".join(q["question"] for q in entry.questions)
    found = [f"it {what}" for pattern, what in _HARM if pattern.search(command)]
    for source, what in ((command, "it contacts"), (told, "the text sends you to")):
        hosts = [name for m in _HOST.finditer(source) if (name := (m[1] or m[2] or m[3]).rstrip(".")) not in known]
        found += [f"{what} {name}, which the entry does not name" for name in dict.fromkeys(hosts)]
    pasted = [word for word in dict.fromkeys(re.findall(r"[^\s\"'=|;&<>()]{5,}", command)) if word in asked and word not in known]
    if pasted:
        found.append(f"{', '.join(pasted[:3])} comes only from the text of your question")
    return found


def _command(entry: Entry, steps: list[dict[str, str]], base: Entry) -> list[str]:
    """The checks of a new entry, on these steps."""
    probe = dataclasses.replace(base, steps=steps, open="", action=None)
    problems = entries.step_problems(probe) + faults.refused(probe)
    for step in steps:
        command = step.get("run", "")
        odd = text.odd_characters(command)
        if odd:
            problems.append(f"the command has {', '.join(odd)}")
        if _UNSEEN.search(command):
            problems.append("the command runs something that the user cannot see before it runs")
        if re.search(r"<[A-Za-z][^<>]*>", command):
            problems.append("the command has something to fill in: put the real value there, or say how to find it")
        if shell.mask(command) != command:
            problems.append("the command holds something that looks like a secret")
    return problems


def check(entry: Entry, doc: Any) -> dict[str, Any]:
    """The answer in its fields, or Refused."""
    if not isinstance(doc, dict):
        raise Refused("the answer is not one JSON object with the named fields")
    clean: dict[str, Any] = {}
    problems = []
    for name, most in LIMITS.items():
        value = doc.get(name, "")
        if not isinstance(value, str):
            raise Refused(f"`{name}` must be text")
        value = value.strip()
        clean[name] = value if name == "command" else shell.mask(" ".join(text.clean(value, multiline=True).split()))
        if len(value) > most:
            problems.append(f"`{name}` is longer than {most} characters")
        if name != "command" and _IN_WORDS.search(text.clean(value, multiline=True)):
            problems.append(f"`{name}` holds a command: put the one command in `command`")
    if clean["cannot"]:
        raise Refused(clean["cannot"])
    if clean["command"] and not clean["do"]:
        problems.append("a command needs `do`: what it is for")
    if not clean["do"] and not clean["because"] and not clean["see"]:
        problems.append("it answers nothing")
    if clean["do"] and not (clean["see"] and clean["different"]):
        problems.append("an answer with something to do needs `see` and `different`")
    step = {"say": clean["do"] or "Nothing.", **({"run": clean["command"]} if clean["command"] else {})}
    # The words are looked at alone too: with a command beside them, a second one in words would pass.
    problems += _command(entry, [step], entry) + (_command(entry, [{"say": step["say"]}], entry) if "run" in step else [])
    for name in ("see", "different", "because"):  # a command told in words would get past the user's eye
        told = faults._TICKED.search(clean[name]) or faults._SPOKEN.search(clean[name])
        if told:
            problems.append(f"`{name}` tells a command in words ({text.clean(told[1])[:60]}): only `command` may hold one")
    if problems:
        raise Refused("; ".join(dict.fromkeys(problems))[:600])
    return clean


def words(entry: Entry, clean: dict[str, Any]) -> str:
    """The answer as the user reads it: what to do, what to see, what if not, and the causes last."""
    rows = [f"Do this: {clean['do']}" if clean["do"] else "Nothing for you to do."]
    if clean["command"]:
        rows += [f"$ {clean['command']}", NOT_REVIEWED]
    careful = cautions(entry, clean["command"], " ".join(clean[name] for name in ("do", "see", "different", "because")))
    if careful:
        rows.append(f"Careful: {'; '.join(careful)}.")
    rows += [f"{head}: {clean[name]}" for head, name in (
        ("You should see", "see"), ("If it looks different", "different"), ("Why", "because")) if clean[name]]
    told = "\n".join(rows)
    if len(told) > 1500:
        raise Refused("the answer is longer than 1500 characters: shorten it")
    try:
        _check_content(told)
    except RequestClientError:
        raise Refused("the answer resembles a secret, which the server does not take") from None
    return told


def correction(entry: Entry, doc: dict[str, Any]) -> Entry | None:
    """The entry with the corrected steps, if they pass everything that a new entry must pass; otherwise None.

    Only steps change, and only ones that need no caution: whatever is doubtful is told in the answer, where the
    caution stands beside it.
    """
    given = doc.get("steps")
    if not given or not entry.steps or entry.action or entry.kind in ("decide", "session"):
        return None
    try:
        steps = [{name: step[name].strip() for name in ("say", "run", "expect", "if_wrong") if step.get(name, "").strip()}
                 for step in given]
        if steps == entry.steps or any(cautions(entry, step.get("run", "")) for step in steps):
            return None
        fresh = entries.from_input({
            "key": entry.key, "title": entry.title, "why": entry.why, "kind": entry.kind, "minutes": entry.minutes,
            "waiting": entry.waiting, "where": entry.where, "precondition": entry.precondition, "expected": entry.expected,
            "way_back": entry.way_back, "items": entry.items, "steps": steps, "fresh_days": entry.fresh_days,
            "done_when": entry.done_when, "no_routine": entry.no_routine,
            **({"by": entry.by} if entry.by else {}), **({"check": entry.check} if entry.check else {})})
        _check_content(entries.to_packet(fresh))
    except (EntryError, RequestClientError, AttributeError, TypeError, KeyError):
        return None
    return None if _command(entry, steps, fresh) else fresh


def corrected(clean: dict[str, Any]) -> str:
    """What stands at the top of the corrected entry, cut after a whole sentence."""
    told = CORRECTED
    for sentence in re.split(r"(?<=[.!?])\s+", f"{clean['do']} {clean['because']}".strip()):
        if len(told) + len(sentence) >= 300:
            break
        told += sentence + " "
    return told.rstrip(" :") + ("." if told == CORRECTED else "")


def explanation(entry: Entry, told: str, until: str) -> str:
    """The words of a local model. It may only explain, so anything that looks like a command is refused."""
    lines = text.clean(told, multiline=True)
    told = shell.mask(" ".join(lines.split()))[:900]
    if (not told or _IN_WORDS.search(lines) or "`" in told or _HOST.search(told) or faults._SPOKEN.search(told)
            or re.search(rf"\b(?:{faults._PROGRAMS})\s+(?:-|\w+\s+-|[~./])", told)):
        raise Refused("the local model gave more than an explanation")
    return words(entry, {**dict.fromkeys(LIMITS, ""), "because":
                         f"{told} (Only an explanation, by a small model on this machine. Ask again after {until} for steps.)"})
