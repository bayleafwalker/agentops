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
from .entry import Entry

LIMITS = {"do": 300, "command": 700, "see": 300, "different": 300, "because": 400, "cannot": 700, "who_knows": 200}
SCHEMA = {"type": "object", "additionalProperties": False, "required": list(LIMITS),
          "properties": {name: {"type": "string"} for name in LIMITS}}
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
# Programs that bring in and run or install something that nobody has read. A flake of this directory is not fetched.
_FETCHED = re.compile(r"\b(?:npx|bunx|uvx|(?:pnpm|yarn)\s+(?:dlx|add|install)|apt(?:-get)?\s+(?:-\S+\s+)*install|npm\s+(?:exec|x|i|install)|uv\s+(?:tool|run\s+--with)|pipx\s+(?:run|install)"
                      r"|pip[\d.]*\s+install|(?:docker|podman)\s+(?:\S+\s+)??(?:run|pull|create)|(?:docker|podman)(?:-|\s+)compose\s(?:[^;|&\n]*?\s)??up|nix-shell\s+(?:-p|--packages)"
                      r"|(?:cargo|go|gem|brew|flatpak)\s+install)(?![\w-])|\bnix-env\s+-\w*i|\bgo\s+run\s+\S+@"
                      r"|\bnix\s+(?:-\S+\s+)*(?:run|shell|develop|build|profile\s+(?:install|add))\s(?:[^;|&\n]*?\s)??[\"']?"
                      r"(?:[a-z][\w+-]*:(?<!path:)|[a-z][\w-]*(?:/[\w./-]+)?#)", re.I)
# Programs that contact a host that is named without `https://`, up to the end of that command.
_CONTACT = re.compile(r"(?<![\w.~-])(ssh|sftp|scp|rsync|mosh|ssh-copy-id|telnet|nc|ncat|curl|wget|git\s+(?:clone|remote\s+add))\s+([^;|&\n()]+)")
_NAME = r"\$\{?\w+\}?|\[[0-9a-fA-F:]+\]|[A-Za-z0-9](?:[\w-]*\w)?(?:\.[\w-]+)*"
_VALUED = {"curl": "oHdAbceuXFmwKTxUErC", "wget": "OoaPUeitTwQ", "ssh": "bcDEeFIiLlmOopQRSWwB", "sftp": "bcDFiloPRSsX", "nc": "eIiMmOopqsTVWwXx"}
_IN_WORDS = re.compile(r"(?m)^\s*[$#>]\s+\S|```")


class Refused(ValueError):
    """The answer does not go to the user. The words are for the next attempt."""


def _known(entry: Entry) -> str:
    doc = entries.as_json(entry)
    for name in ("questions", "question", "last_attempt_failed", "partly_done", "left_to_author", "doubt"):
        doc.pop(name, None)
    return str(doc)


def _contacted(command: str) -> list[str]:
    """The hosts that a command names without a scheme."""
    found = []
    for match in _CONTACT.finditer(command):
        program, skip, first = match[1].split()[0], False, True
        valued = _VALUED.get({"ncat": "nc"}.get(program, program), "")
        for word in (w.strip("\"'") for w in re.sub(r"-J\s+", "-J", match[2]).split()):
            if skip:
                skip = False
            elif word.startswith("-J") and program in ("ssh", "scp", "sftp"):
                found += [part.rpartition("@")[2].partition(":")[0] for part in word[2:].split(",")]
            elif word.startswith("-"):
                takes = next((n for n, letter in enumerate(word) if n and letter in valued), 0) if word[:2] != "--" else 0
                skip = takes == len(word) - 1 > 0  # the first letter that takes a value is the last: the value is the next word
            else:
                if program in ("scp", "rsync", "git"):
                    host = re.match(rf"(?:[^@\s/:]+@)?({_NAME}):(?!//)", word)
                elif program in ("curl", "wget"):
                    host = re.match(rf"(?:[^@\s/]+@)?({_NAME})(?=[:/?]|$)(?!://)", word)
                else:
                    host = re.match(rf"(?:[^@\s]+@)?({_NAME})(?=:|$)", word) if first else None
                first = False
                found += [host[1]] if host else []
    return found


def _named(host: str, known: str) -> bool:
    return bool(re.search(rf"(?<![\w.-]){re.escape(host)}(?![\w-]|\.\w)", known))


def cautions(entry: Entry, command: str, told: str = "") -> list[str]:
    """What a reader should know before running it, found by this program and not by the model."""
    known, asked = _known(entry), "\n".join(q["question"] for q in entry.questions)
    found = [f"it {what}" for pattern, what in _HARM if pattern.search(command)]
    if _FETCHED.search(command):
        found.append("it fetches a program from the network and runs or installs it")
    for source, what, more in ((command, "it contacts", _contacted(command)), (told, "the text sends you to", [])):
        hosts = [name for name in [*((m[1] or m[2] or m[3]).rstrip(".") for m in _HOST.finditer(source)), *more] if not _named(name, known)]
        found += [f"{what} {name}, which the entry does not name" for name in dict.fromkeys(hosts)]
    pasted = [word for word in dict.fromkeys(re.findall(r"[^\s\"'=|;&<>()]{5,}", command)) if word in asked and word not in known]
    if pasted:
        found.append(f"{', '.join(pasted[:3])} comes only from the text of your question")
    return found


def _command(entry: Entry, step: dict[str, str]) -> list[str]:
    """The checks of a new entry, on this as its only step."""
    probe = dataclasses.replace(entry, steps=[step], open="", action=None)
    problems, command = entries.step_problems(probe) + faults.refused(probe), step.get("run", "")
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
    if clean["cannot"]:  # that is a result too: said once, whole, and nothing beside it
        clean = {**dict.fromkeys(LIMITS, ""), "cannot": clean["cannot"], "who_knows": clean["who_knows"]}
        if not clean["who_knows"]:
            problems.append("`cannot` needs `who_knows`: who or what could tell")
    elif clean["command"] and not clean["do"]:
        problems.append("a command needs `do`: what it is for")
    if not any(clean[name] for name in ("do", "because", "see", "cannot")):
        problems.append("it answers nothing")
    if clean["do"] and not (clean["see"] and clean["different"]):
        problems.append("an answer with something to do needs `see` and `different`")
    step = {"say": clean["do"] or "Nothing.", **({"run": clean["command"]} if clean["command"] else {})}
    # The words are looked at alone too: with a command beside them, a second one in words would pass.
    problems += _command(entry, step) + (_command(entry, {"say": step["say"]}) if "run" in step else [])
    for name in ("see", "different", "because", "cannot", "who_knows"):  # a command told in words would get past the user's eye
        told = faults._TICKED.search(clean[name]) or faults._SPOKEN.search(clean[name])
        if told:
            problems.append(f"`{name}` tells a command in words ({text.clean(told[1])[:60]}): only `command` may hold one")
    if problems:
        raise Refused("; ".join(dict.fromkeys(problems))[:600])
    return clean


def words(entry: Entry, clean: dict[str, Any]) -> str:
    """The answer as the user reads it: what to do, what to see, what if not, and the causes last."""
    rows = [f"Do this: {clean['do']}" if clean["do"] else f"This cannot be told from here: {clean['cannot']}" if clean["cannot"]
            else "Nothing for you to do."]
    if clean["command"]:
        rows += [f"$ {clean['command']}", NOT_REVIEWED]
    careful = cautions(entry, clean["command"], " ".join(clean[name] for name in LIMITS if name != "command"))
    if careful:
        rows.append(f"Careful: {'; '.join(careful)}.")
    rows += [f"{head}: {clean[name]}" for head, name in (
        ("You should see", "see"), ("If it looks different", "different"), ("Why", "because"), ("Who could tell", "who_knows"))
             if clean[name] and (name != "who_knows" or clean["cannot"])]
    if shell.MASK in "".join(rows):
        rows.append("Part of this was hidden because it looked like a password.")
    told = "\n".join(rows)
    if len(told) > 1500:
        raise Refused("the answer is longer than 1500 characters: shorten it")
    try:
        _check_content(told)
    except RequestClientError:
        raise Refused("the answer resembles a secret, which the server does not take") from None
    return told


def explanation(entry: Entry, told: str, until: str) -> str:
    """The words of a local model. It may only explain, so anything that looks like a command is refused."""
    lines = text.clean(told, multiline=True)
    told = shell.mask(" ".join(lines.split()))[:900]
    if (not told or _IN_WORDS.search(lines) or "`" in told or _HOST.search(told) or faults._SPOKEN.search(told)
            or re.search(rf"\b(?:{faults._PROGRAMS})\s+(?:-|\w+\s+-|[~./])", told)):
        raise Refused("the local model gave more than an explanation")
    return words(entry, {**dict.fromkeys(LIMITS, ""), "because":
                         f"{told} (Only an explanation, by a small model on this machine. Ask again after {until} for steps.)"})
