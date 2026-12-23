#!/usr/bin/env python3
"""The shell of an inbox successor session: runs its two sprintctl commands, nothing else.

OpenCode's permission rules match the command text, but a real shell then
interprets it. They let `export BASH_ENV='$(...)'` on a line before a permitted
command through, and the payload ran inside sprintctl's own bash wrapper. With
SHELL pointing here, OpenCode calls `successor_shell.py -c COMMAND`, and no shell
ever sees the command: it is split into words, checked against the exact options
of the two commands, and executed with an environment the session cannot set.

SHELL must name an existing file: OpenCode falls back to bash when it does not.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import sys

_RUN = re.compile(r"run_[0-9A-Z]{26}\Z")
_NUMBER = re.compile(r"[0-9]{1,18}\Z")
_KEY = re.compile(r"[A-Za-z0-9._:-]{8,128}\Z")
_TEXT = re.compile(r"[^\x00]+\Z")
COMMANDS = {
    "context": {"--run-id": _RUN, "--limit": _NUMBER, "--after-note-id": _NUMBER, "--after-chain-seq": _NUMBER},
    "note": {"--run-id": _RUN, "--note": _TEXT, "--idempotency-key": _KEY},
}
REQUIRED = {"context": {"--run-id"}, "note": {"--run-id", "--note", "--idempotency-key"}}
# From the server's environment, which its unit sets. Everything else is dropped.
KEEP = ("HOME", "LANG", "LC_ALL", "NIX_SSL_CERT_FILE", "PATH", "SPRINTCTL_BACKEND", "SSL_CERT_FILE", "TZ")


class Refused(ValueError):
    pass


def parse(command: str) -> list[str]:
    """The words to execute, or Refused."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.commenters = ""
    lexer.whitespace_split = True
    try:
        words = list(lexer)
    except ValueError as exc:
        raise Refused(f"cannot read the command: {exc}") from None
    if words[:2] != ["sprintctl", "run"] or len(words) < 3 or words[2] not in COMMANDS:
        raise Refused("only `sprintctl run context` and `sprintctl run note` are available")
    allowed, seen, rest = COMMANDS[words[2]], {}, words[3:]
    while rest:
        name, joined, value = rest.pop(0).partition("=")
        if name not in allowed or name in seen:
            raise Refused(f"unexpected or repeated argument for sprintctl run {words[2]}")
        if not joined:
            if not rest:
                raise Refused(f"{name} needs a value")
            value = rest.pop(0)
        if not allowed[name].match(value):
            raise Refused(f"{name} has an invalid value")
        seen[name] = value
    if REQUIRED[words[2]] - set(seen):
        raise Refused("missing " + ", ".join(sorted(REQUIRED[words[2]] - set(seen))))
    return ["sprintctl", "run", words[2], *(f"{name}={value}" for name, value in seen.items())]


def main(argv: list[str]) -> int:
    if argv == ["--help"]:
        print(__doc__)
        return 0
    try:
        if len(argv) != 2 or argv[0] != "-c":
            raise Refused("usage: -c COMMAND")
        words = parse(argv[1])
    except Refused as exc:
        print(f"successor-shell: refused: {exc}", file=sys.stderr)
        return 126
    program = shutil.which("sprintctl")
    if program is None:
        print("successor-shell: sprintctl is not installed", file=sys.stderr)
        return 127
    os.execve(program, words, {name: os.environ[name] for name in KEEP if name in os.environ})
    return 126  # not reached


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
