"""The usual faults of an entry, found when it is added. Entries that are on the list already are not judged.

`refused` is what would leave the user stuck; `hints` is what an author should look at again.
Each message says what to do instead.
"""
from __future__ import annotations

import re
import shlex

from .entry import Entry

LONG = 45  # minutes; from here on it may be a sitting and not steps
SESSION = 'an entry of the kind "session" (agentops todo add --example session)'
_PROGRAMS = ("agentops|apt|bash|brew|cargo|cd|chmod|claude|codex|cp|curl|docker|export|flux|gh|git|helm|install|journalctl|jq|"
             "kubectl|make|mkdir|mv|nix|nix-shell|nixos-rebuild|node|npm|npx|opencode|pip|podman|python3?|rm|rsync|scp|sh|"
             "ssh|sudo|systemctl|talosctl|tar|terraform|uv|uvx|wget|yarn")
_TICKED = re.compile(rf"`\s*(?:\$ )?((?:(?:{_PROGRAMS})\s|[~.]?/)[^`]+)`")
_SPOKEN = re.compile(rf"(?i:\b(?:run|type|execute)):?\s+((?:{_PROGRAMS})\s+(?!(?:and|or|to|in|on|with|the|a|"
                     r"passphrase|password|passcode|pin|key|code|credentials|username|name|address)\b)[^\s,.;]+)")
_BY_HAND = re.compile(r"(?i)^\W*(?:then\s+)?(?:create|write|edit|change|append|add|put)\b[^.]*?"
                      r"(?<![\w.~/-])((?!/(?:dev|mnt|media|run)\b)(?:~|\.{1,2})?/[\w.~-]+(?:/[\w.~-]+)*)")
_AGENT = r"(?:an?|the|another|your|a fresh|a new)\s+(?:\w+\s+)?(?:agent|claude|codex)\b(?:\s+session)?"
_AGENTS_WORK = re.compile(rf"(?i)\b(?:ask|let|have|get|tell)\s+{_AGENT}\s+to\b")
_TELLS = re.compile(rf"(?i)\b(?:tell|send|give|report)\b.*\b{_AGENT}")
# Words in capitals that are what they say, and not a place for something else.
_REAL = re.compile(r"HEAD|(?:ORIG|FETCH|MERGE)_HEAD|EOF|GET|POST|PUT|PATCH|DELETE|OPTIONS|TRUE|FALSE|YES|NO|ON|OFF|OK|ALL|NONE|NULL|"
                   r"(?:SIG)?(?:HUP|INT|TERM|KILL|QUIT|STOP|CONT|USR[12])|UTC|JSON|YAML|CSV|"
                   r"SELECT|FROM|WHERE|AND|OR|NOT|IN|INSERT|INTO|UPDATE|SET|LIMIT|ORDER|BY|MAKEFILE|README|LICENSE|EXIT|ERR|DONE")
_USUAL = re.compile(r"N{1,3}|X{1,3}|ID|NAME|KEY|VALUE|PATH|FILE|DIR|HOST|USER|DATE|VERSION|BRANCH|TAG|TITLE|CARD|NUMBER|MINUTES|"
                    r"FOO|BAR|TODO|TBD|FIXME|(?:MY|YOUR|SOME)[_-]\w+")

# Here such a word is what is looked for, shown or set.
_LITERAL = ("grep", "egrep", "fgrep", "rg", "ag", "ack", "sed", "awk", "printenv", "echo", "printf", "export", "unset")


def placeholders(command: str, say: str = "") -> tuple[list[str], list[str]]:
    """Words of a command that stand for something else: surely, and perhaps."""
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|")
        lexer.whitespace_split, lexer.commenters = True, ""
        words = list(lexer)
    except ValueError:
        words = command.split()
    sure, perhaps, program = [], [], ""
    if "..." in words:
        sure.append("...")
    for word in words:
        if re.fullmatch(r"[;&|]+", word):
            program = ""
            continue
        if program in ("", "sudo", "git") and not re.match(r"\w+=", word):
            program = word.rpartition("/")[2]  # of git, what it is to do
        value = word.partition("=")[2] if re.match(r"(?:-{1,2}[\w-]+|[a-z][\w-]*)=", word) else word
        if not re.fullmatch(r"[A-Z][A-Z0-9]*(?:[_-][A-Z0-9]+)*", value) or _REAL.fullmatch(value):
            continue
        named = re.search(rf"(?i:replace|fill in|change|instead of|your own|substitute)[^.]*\b{re.escape(value)}\b", say)
        if named or program not in _LITERAL:
            (sure if named or _USUAL.fullmatch(value) else perhaps).append(value)
    return list(dict.fromkeys(sure)), list(dict.fromkeys(perhaps))


def refused(entry: Entry) -> list[str]:
    problems = []
    for number, command in entry.commands:
        place = f"step {number}" if number else "`open`"
        say = entry.steps[number - 1]["say"] if number else ""
        for word in placeholders(command, say)[0]:
            problems.append(f"{place} has the placeholder {word} in its command: put the real value there. If only the user "
                            "can know it, " + (f"write <{word.casefold().strip('.') or 'what to fill in'}> and the page asks for it"
                                               if number else "leave the command out and say in `ready` what to open"))
        if not number and re.search(r"<[A-Za-z][^<>]*>", command):
            problems.append("`open` has something to fill in: it must work as it is; otherwise leave it out")
    for number, step in enumerate(entry.steps, 1):
        if step.get("run"):
            continue
        say = step["say"]
        told = _TICKED.search(say) or _SPOKEN.search(say)
        if told:
            problems.append(f"step {number} describes a command only in words ({told[1].strip()[:60]}): put it in `run`, so that "
                            "the user can start it with Enter")
        elif _AGENTS_WORK.search(say):
            problems.append(f"step {number} asks the user to pass work to an agent: do it yourself, before or after the entry")
        elif made := _BY_HAND.search(say):
            problems.append(f"step {number} has the user write a file by hand ({made[1].rstrip('.')}): make the file yourself, or give the "
                            "command that makes it")
    return problems


def hints(entry: Entry) -> list[str]:
    found = []
    for number, command in entry.commands:
        say = entry.steps[number - 1]["say"] if number else ""
        for word in placeholders(command, say)[1]:
            found.append(f"{word} in {f'step {number}' if number else '`open`'} looks like a placeholder: if it is one, put "
                         "the real value there")
    without = [n for n, step in enumerate(entry.steps, 1) if not step.get("run")]
    if entry.kind in ("hands", "look") and without and len(without) == len(entry.steps):
        found.append("none of its steps has a command: give one if there is one; if the user has to sit down for it, make it "
                     + SESSION)
    elif len(without) > 2:
        found.append(f"{len(without)} steps have no command: put them into one script if a program can do them, and leave out "
                     "what only explains")
    if entry.steps and entry.minutes >= LONG:
        found.append(f"{entry.minutes} minutes is long for steps. That is fine if a command runs that long or the hands need it; "
                     f"keep the minutes honest. If the user makes or judges something in that time, make it {SESSION}")
    if any(_TELLS.search(entry.steps[n - 1]["say"]) for n in without):
        found.append("a step tells the user to report to an agent: leave it out, `agentops todo results --mine` tells you")
    return found
