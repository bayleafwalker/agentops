"""Make text from requests safe to show, and turn times into plain words.

Everything an agent wrote is untrusted: it may hold escape sequences, direction
overrides or invisible characters that would let it paint over the tool's own words.
"""
from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timedelta, timezone

_ESCAPE = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?"      # OSC (titles, links, clipboard)
    r"|\x1b[PX^_][^\x1b]*(?:\x1b\\)?"          # DCS, SOS, PM, APC
    r"|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]?"      # CSI
    r"|\x1b[ -/]*[0-~]?"                       # other escapes
)
_MAX_MARKS = 3
# Letters and marks that look like nothing at all, although their category says otherwise.
_BLANK = re.compile("[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2800\u3164\ufe00-\ufe0f\uffa0\U000e0100-\U000e01ef]")
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def clean(value: object, *, multiline: bool = False) -> str:
    """Drop escape sequences and show every other invisible or control character as `?`."""
    source = _ESCAPE.sub("?", str(value).replace("\r\n", "\n"))
    out: list[str] = []
    marks = 0
    for char in source:
        if char == "\n" and multiline:
            out.append(char)
            marks = 0
            continue
        if char in "\n\t":
            out.append(" ")
            continue
        category = unicodedata.category(char)
        if _BLANK.match(char) or category[0] == "C" or category in ("Zl", "Zp"):
            out.append("?")
        elif category in ("Mn", "Me"):
            marks += 1
            if marks <= _MAX_MARKS:
                out.append(char)
        else:
            marks = 0
            out.append(" " if category == "Zs" else char)
    return "".join(out)


def without_escapes(value: str) -> str:
    return _ESCAPE.sub("", value)


def cells(text: str) -> int:
    return sum(0 if unicodedata.combining(c) else 2 if unicodedata.east_asian_width(c) in "WF" else 1
               for c in text)


def clip(text: str, width: int) -> str:
    if cells(text) <= width:
        return text
    out, used = "", 0
    for char in text:
        used += cells(char)
        if used > max(width - 3, 0):
            break
        out += char
    return out.rstrip() + "..."


def fold(value: str, width: int) -> list[str]:
    """Cut into rows by what the terminal shows, keeping every space."""
    rows = []
    for part in value.split("\n"):
        row, used = "", 0
        for char in part:
            size = cells(char)
            if used + size > width and row:
                rows.append(row)
                row, used = "", 0
            row, used = row + char, used + size
        rows.append(row)
    return rows


def wrap(value: str, width: int, indent: str = "") -> list[str]:
    """Wrap prose at words, by display width. Runs of spaces shrink to one."""
    room = max(width - cells(indent), 10)
    lines: list[str] = []
    for part in value.split("\n"):
        line = ""
        for word in part.split():
            if line and cells(line) + 1 + cells(word) <= room:
                line += " " + word
                continue
            if line:
                lines.append(line)
            *full, line = fold(word, room)
            lines += full
        lines.append(line)
    return [indent + line for line in lines]


def beside(parts: list[str], width: int, gap: str = "   ") -> list[str]:
    """Short pieces side by side; a row ends between two pieces and not inside one."""
    rows: list[str] = []
    for part in parts:
        if rows and cells(rows[-1] + gap + part) <= width:
            rows[-1] += gap + part
        else:
            rows.append(part)
    return rows


def quote(value: object, width: int) -> list[str]:
    """Foreign text: every row starts with `| ` at the left edge, which the tool's own rows never do."""
    return ["| " + row for row in wrap(clean(value, multiline=True), width - 2)]


_COPYABLE = re.compile(r"`([^`\n]+)`|(\S*/\S*)")


def whole(value: object, rows: list[str]) -> list[str]:
    """The commands, paths and links in a text that `rows` cut in two; each safe to show as it is."""
    found: list[str] = []
    for line in map(str.strip, str(value).split("\n")):
        if line.startswith("$ "):  # a command in an answer
            found.append(line[2:])
        elif re.search(r"^~?/|(?:^|\s)--?[A-Za-z]", line):  # a path, or it has options and so is a command itself
            found.append(line)
        else:
            found += [m[1] or m[2].strip("`").rstrip(".,;:") for m in _COPYABLE.finditer(line)]
    return [part for part in dict.fromkeys(found) if not odd_characters(part) and not any(part in r for r in rows)]


def visible(command: str) -> str:
    """Every character that is not plain ASCII written as its number."""
    return "".join(c if c == "\n" or " " <= c <= "~" else f"\\u{ord(c):04x}" for c in command)


def odd_characters(command: str) -> list[str]:
    """What a reader cannot see or could mistake in a command."""
    found = [f"U+{ord(c):04X}" for c in dict.fromkeys(command) if c != "\n" and not " " <= c <= "~"]
    if "\n" in command.strip("\n"):
        found.append("more than one line")
    if re.search(r" {4,}", command):
        found.append("a long gap")
    return found


def now() -> datetime:
    return datetime.now(timezone.utc)


def stamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError("not a time")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("time without a timezone")
    return parsed


def ago(value: datetime, at: datetime | None = None) -> str:
    seconds = max(((at or now()) - value).total_seconds(), 0)
    for size, word in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if seconds >= size:
            count = int(seconds // size)
            return f"{count} {word}{'' if count == 1 else 's'} ago"
    return "just now"


def day(value: datetime) -> str:
    try:
        local = value.astimezone()
    except OverflowError:  # the last or first day that a date can have
        local = value
    return f"{local:%a} {local.day} {local:%b}" + ("" if local.year == now().year else f" {local.year}")


def effort(minutes: int) -> str:
    if minutes < 60:
        return f"{minutes} min"
    return f"{minutes / 60:.1f}".removesuffix(".0") + " h"


def until(answer: str, at: datetime | None = None) -> datetime | None:
    """`3d`, `2w`, `tomorrow`, `friday` or `2027-01-31`: that day at 06:00 local time."""
    local = (at or now()).astimezone()
    word = answer.strip().casefold()
    days = None
    match = re.fullmatch(r"(\d{1,3})\s*(d|w|day|days|week|weeks)", word)
    if match:
        days = int(match[1]) * (7 if match[2].startswith("w") else 1)
    elif word == "tomorrow":
        days = 1
    else:
        names = [name for name in WEEKDAYS if len(word) >= 3 and name.startswith(word)]
        if len(names) == 1:
            days = (WEEKDAYS.index(names[0]) - local.weekday() - 1) % 7 + 1
    if days is not None:
        target = local.date() + timedelta(days=days)
    else:
        try:
            target = datetime.strptime(word, "%Y-%m-%d").date()
        except ValueError:
            return None
    # A naive local time picks up the offset in force on that day, not today's.
    try:
        result = datetime(target.year, target.month, target.day, 6).astimezone()
    except (OverflowError, ValueError):  # too close to the last or first day that a date can have
        return None
    return result.astimezone(timezone.utc) if result > local else None
