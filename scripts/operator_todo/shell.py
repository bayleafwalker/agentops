"""Commands that an agent wrote and the user starts: find what is missing, run them, mask secrets.

A command runs in a terminal of its own whose input and output pass through unchanged,
so that it can ask for a password or draw as usual while its last lines are kept.
"""
from __future__ import annotations

import errno
import fcntl
import os
import pty
import re
import select
import signal
import sys
import termios
import time
import tty
from collections.abc import Collection, Mapping
from pathlib import Path

from . import text

MASK = "[masked]"
_KEEP = 64 * 1024
_NAMES = (r"(?:passw(?:or)?d|passphrase|passcode|secret|token|credential|authori[sz]ation|cookie|private[_-]?key"
          r"|preshared[_-]?key|api[_-]?key|access[_-]?key|key-data|\bpass(?=\s*[=:]))")
_PLAIN = (r"(?:is|was|are|were|be|been|has|have|had|does|did|do|can|cannot|could|will|would|must|may|might|should|not|no|never|only|also|already"
          r"|and|or|but|nor|if|when|then|than|that|this|which|who|the|a|an|its|your|their|for|of|on|to|in|at|from|by|with|without|as|into)")
_STATE = (r"(?:needed|required|missing|wrong|right|correct|invalid|valid|expired|refused|accepted|rejected|empty|unset|set|stored|kept|used"
          r"|unused|unchanged|changed|readable|there|here|files?|store|prompt|manager|names?|itself|option|flag)")
_ENDS = r"[,;.!?)]*(?:\s|$)"
# A word that also begins some passphrases, such as `correct`, is prose only at an end or before a plain word.
_PROSE = rf"(?i:\[masked\]|{_PLAIN}{_ENDS}|{_STATE}(?:[,;.!?)]|\s*$|\s+{_PLAIN}{_ENDS}))"
_STOP = r"(?:(?=[.!?][\"')]*\s+[A-Z(])|(?=[.!?]?$))"  # the end of a sentence or of the line
_VALUE = rf"(?!{_PROSE})\S[^\n]*?{_STOP}"
# In such prose still: a word of letters and digits.
_CODE = re.compile(r"(?<![\w/.-])(?=[^\s]*[A-Za-z])(?=[^\s]*[0-9])[\w!@#$%^&*+-]{6,}(?=[\"'.,;:!?)]*(?:\s|$))")
# Rather too much than too little: the user sees the text, and a word too many can be sent again as a question.
_SECRETS = (
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S), MASK),
    # The end of a key whose beginning was cut off.
    (re.compile(r"(?:^[A-Za-z0-9+/=]+\n)*^-----END [A-Z ]*PRIVATE KEY-----", re.M), MASK),
    (re.compile(r"\b(?:gh[pousr]_|github_pat_|glpat-|sk-|[srp]k_(?:live|test)_|whsec_|xox[a-z]-|hv[sb]\.|npm_|AKIA|ASIA"
                r"|AIza)[A-Za-z0-9_.-]{8,}"), MASK),
    (re.compile(r"\bAGE-SECRET-KEY-[A-Z0-9]+"), MASK),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]*)?"), MASK),
    (re.compile(r"(?i)\b((?:bearer|basic)\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1" + MASK),
    (re.compile(r"(://)[^\s\"']*@"), r"\1" + MASK + "@"),
    # The whole rest of the line. The separator goes too: the server refuses any text of the form `password: ...`.
    (re.compile(rf"(?im)^(.*?{_NAMES}[\w-]*[\"']?)[ \t]*[=:>][ \t]*\S.*$"), r"\1 " + MASK),
    (re.compile(rf"(?im)^(.*?(?<!\S)--?[\w-]*{_NAMES}[\w-]*)[ \t]+(?!(?:option|flag)\b)\S.*$"), r"\1 " + MASK),
    # Without a separator it may be prose: up to the end of the sentence, and not if an ordinary word follows.
    (re.compile(rf"((?i:{_NAMES}[\w-]*[\"']?[ \t]+(?:(?:for|of|on|to|in|at|from)[ \t][^\n:=]{{0,80}}?)?(?:(?<=[ \t])(?:is|was)\b[ \t]*:?|[:=])))"
                rf"[ \t]+{_VALUE}", re.M), r"\1 " + MASK),
    (re.compile(rf"((?i:{_NAMES}[\w-]*[\"']?))[ \t]+{_VALUE}", re.M), r"\1 " + MASK),
    (re.compile(rf"(?i:{_NAMES})[^\n]*?{_STOP}", re.M), lambda m: _CODE.sub(MASK, m[0])),
    (re.compile(r"(?im)^(.*\b(?:mysql|mariadb|sshpass)\S*\s(?:.*\s)?-p)[ \t]*\S+"), r"\1" + MASK),
    (re.compile(r"\b(?=[\w+-]*[a-z])(?=[\w+-]*[A-Z])(?=[\w+-]*[0-9])[\w+-]{32,}={0,2}"), MASK),
    (re.compile(r"(?<![\w/+=])(?=[\w/+]*[a-z])(?=[\w/+]*[A-Z])(?=[\w/+]*[0-9])[A-Za-z0-9/+]{40}(?![\w/+=])"), MASK),
)
_ANGLED = re.compile(r"<[A-Za-z](?:[\w .:-]*[\w.])?>")
_OTHER = re.compile(r"\bYOUR[_-]\w+|\bXXX+\b|(?<=\s)(?:N|NN|\.\.\.)(?=\s|$)")
_SHORT = ("N", "NN", "...")
_NAMED = re.compile(r"\b(?:replace|fill in|change)\s+([A-Z][A-Z0-9_]+)\b", re.I)
_BASH = {"HOME", "PATH", "PWD", "OLDPWD", "SHELL", "HOSTNAME", "UID", "EUID", "PPID", "RANDOM", "SECONDS", "LINENO",
         "IFS", "REPLY", "EPOCHSECONDS", "SRANDOM", "HOSTTYPE", "OSTYPE", "MACHTYPE", "BASH", "BASHPID"}
# With an operator too, such as ${NAME%/}, but not with one that supplies a default.
_VARIABLE = re.compile(r"\$(?:\{[#!]?([A-Za-z_]\w*)(?!\w|:?[-=?+])|([A-Za-z_]\w*))")
# What means nothing to any shell, quoted or not, however often it is evaluated. Not `-` first: that is an option.
_PLAIN = re.compile(r"[A-Za-z0-9._:/@%+=,][A-Za-z0-9._:/@%+=,-]*")


def mask(value: str) -> str:
    """Hide what looks like a secret. It catches the usual forms, not every one."""
    for pattern, instead in _SECRETS:
        value = pattern.sub(instead, value)
    return value


def _outside_single_quotes(command: str) -> str:
    """What bash would expand: without '...' and without escaped characters."""
    out, quote, at = "", "", 0
    while at < len(command):
        char = command[at]
        if quote == "'":
            quote = "" if char == "'" else quote
        elif char == "\\":
            at += 1
        elif char == '"':
            quote = "" if quote else char
        elif char == "'" and not quote:
            quote = char
        else:
            out += char
        at += 1
    return out


def missing(command: str, say: str = "", env: Mapping[str, str] = os.environ,
            known: Collection[str] = (), carried: Collection[str] = ()) -> list[str]:
    """What must still be filled in: `<name>`, a word that the step says to replace, or a variable without a value.

    Variables in `known` belong to the entry, so the environment does not supply them. Those in `carried`
    come from an earlier step: only this tool can fill them in, so every mention counts, however it is quoted.
    """
    found = [m[0] for m in _ANGLED.finditer(command)] + [m[0] for m in _OTHER.finditer(command)]
    found += [m[1] for m in _NAMED.finditer(say) if m[1].isupper() and re.search(rf"\b{m[1]}\b", command)]
    for m in _VARIABLE.finditer(_outside_single_quotes(command)):
        name = m[1] or m[2]
        set_here = re.search(rf"(?:^|[\s;&|(]){name}\+?=|\b(?:for|select) {name}\b"
                             rf"|\b(?:read|mapfile|readarray|printf -v|getopts)\b[^;&|]*\b{name}\b", command)
        if not set_here and ("$" + name in known or name not in env and name not in _BASH):
            found.append("$" + name)
    found += [name for name in carried if re.search(rf"\b{name[1:]}\b", command)]
    return list(dict.fromkeys(found))


def is_plain(value: str) -> bool:
    return bool(_PLAIN.fullmatch(value))


def _spot(name: str) -> str:
    if name.startswith("$"):
        return rf"\$(?:\{{{name[1:]}\}}|{name[1:]}(?!\w))"
    if name[0] == "<":
        return re.escape(name)
    if name in _SHORT:  # so short that it also stands for other things: only as a word of its own
        return rf"(?<!\S){re.escape(name)}(?!\S)"
    return rf"(?<!\s-)(?<!\s--)\b{re.escape(name)}\b"  # but not an option of that name


def fillable(command: str, name: str) -> bool:
    """Whether every mention of `name` can be replaced by its value as plain text.

    Not after a backslash or another variable, where the value would change what bash reads there, and
    not right before < or >, where bash takes a number for a file descriptor.
    """
    spot = re.compile(_spot(name))
    places = [(command[:m.start()], command[m.end():]) for m in spot.finditer(command)]
    if not places or any(re.search(r"(?:\\|\$\w*)\Z", before) or re.match(r"\}?[<>]", after) for before, after in places):
        return False
    rest = spot.sub(" ", command)
    if name == "...":
        return name not in rest
    if name in _SHORT:  # -N is an option; any other N may or may not be meant
        return not re.search(rf"\b{name}\b", re.sub(rf"(?<!\S)--?{name}\b", " ", rest))
    return not name.startswith("$") or not re.search(rf"\b{name[1:]}\b", rest)


def fill(command: str, names: Collection[str], values: Mapping[str, str]) -> tuple[str, list[str]]:
    """The command with the values in it, as plain text, and the names that could not be filled in.

    Only a value of plain characters goes in. It then does not matter whether it lands in quotes,
    in `eval`, or in a command for another shell or machine.
    """
    good = [n for n in names if n in values and is_plain(values[n]) and fillable(command, n)]
    if good:
        parts = re.compile("|".join(f"(?P<n{i}>{_spot(n)})" for i, n in enumerate(good)))
        command = parts.sub(lambda m: values[good[int((m.lastgroup or "n0")[1:])]], command)
    return command, [n for n in names if n not in good]


def plain(raw: bytes) -> str:
    """The output as it stood on the screen, without colours and redrawn progress."""
    shown = text.without_escapes(raw.decode(errors="replace")).replace("\r\n", "\n")
    rows = [text.clean(row.rstrip("\r").rpartition("\r")[2]).rstrip() for row in shown.split("\n")]
    return "\n".join(rows).strip("\n")


def run(command: str, place: Path) -> tuple[int, str]:
    """Run with bash; the exit status (negative: the signal) and the end of the output."""
    fd = sys.stdin.fileno()
    before = termios.tcgetattr(fd)
    pid, main = pty.fork()
    if pid == 0:  # the child
        try:
            os.chdir(place)
            # A window that the command opened must outlive this terminal.
            signal.signal(signal.SIGHUP, signal.SIG_IGN)
            os.execvp("bash", ["bash", "-c", command])
        except OSError as exc:
            os.write(2, f"it could not start: {exc.strerror}\n".encode())
        os._exit(127)

    def size(*_: object) -> None:
        fcntl.ioctl(main, termios.TIOCSWINSZ, fcntl.ioctl(fd, termios.TIOCGWINSZ, b"\0" * 8))

    kept, status = b"", None
    resized = signal.signal(signal.SIGWINCH, size)
    try:
        size()
        tty.setraw(fd, termios.TCSANOW)
        sources = [fd, main]
        while status is None:
            # The exit ends it, not the end of output: something in the background may keep that open.
            done, code = os.waitpid(pid, os.WNOHANG)
            if done:
                status = code
            while True:
                able = select.select(sources, [], [], 0 if status is not None else 0.1)[0]
                if main in able:
                    data = _read(main)
                    if not data:
                        sources = [s for s in sources if s != main]
                        time.sleep(0.02)
                        break
                    _write(1, data)
                    kept = (kept + data)[-_KEEP:]
                if fd in able and status is None:
                    data = _read(fd)
                    if not data:
                        sources = [s for s in sources if s != fd]
                    else:
                        _write(main, data)
                if main not in able or status is None:
                    break
    finally:
        signal.signal(signal.SIGWINCH, resized)
        termios.tcsetattr(fd, termios.TCSANOW, before)
        os.close(main)
    return os.waitstatus_to_exitcode(status), plain(kept)


def _write(fd: int, data: bytes) -> None:
    while data:
        data = data[os.write(fd, data):]


def _read(fd: int) -> bytes:
    try:
        return os.read(fd, 65536)
    except OSError as exc:
        if exc.errno == errno.EIO:  # the other side is closed
            return b""
        raise
