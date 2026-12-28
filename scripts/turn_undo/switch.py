"""`agentops undo switch`: put the hooks of `agentops undo` into the settings of Claude Code and Codex, or take them out.

The file is changed as text. Only our own entries are added, each at the end of its event's
list, so every other byte and every other entry's position stay as they are; taking them out
again gives back the file as it was. Both results are checked before anything is written.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import stat
import sys
import tempfile
import time
from pathlib import Path

HOOK = "scripts/turn_undo/hook.py"
OURS = re.compile(r"python3 -SE (?:'[^']*|[^\s';|&]*)/scripts/turn_undo/(?:hook|touch)\.py'? 2>/dev/null \|\| true")
TOOLS = {
    "claude": ("Claude Code", "CLAUDE_CONFIG_DIR", ".claude", "settings.json",
               {"UserPromptSubmit": "", "PreToolUse": "Bash|Edit|Write|MultiEdit|NotebookEdit|Monitor|mcp__.*",
                "PostToolUse": "Edit|Write|MultiEdit",
                "Stop": "", "StopFailure": "", "Interrupt": "", "SubagentStart": "", "SubagentStop": "",
                "SessionEnd": ""}),
    "codex": ("Codex", "CODEX_HOME", ".codex", "hooks.json",
              {"UserPromptSubmit": "", "PreToolUse": "Bash|apply_patch|mcp__.*", "Stop": "", "SubagentStart": "", "SubagentStop": "",
               "SessionEnd": ""})}


KNOW = """Good to know:
  Undo also takes back your own edits made during that turn, and it can't recognise changes by
  programs that go on in the background after a session ends, so read the preview.
  If you use /clear while something is running, later undos in that folder may be refused for
  up to 7 days; --only FILE still works."""


class Stop(Exception):
    """A plain reason to change nothing."""


# --- JSON as text -------------------------------------------------------------------

def no_twins(pairs: list) -> dict:
    if len({k for k, _ in pairs}) != len(pairs):
        raise Stop("a name appears twice in one object")
    return dict(pairs)


def parse(text: str) -> dict:
    try:
        data = json.loads(text, object_pairs_hook=no_twins)
    except (ValueError, RecursionError) as exc:
        raise Stop(f"it is not plain JSON ({exc})") from None
    hooks = data.get("hooks", {}) if isinstance(data, dict) else None
    if not isinstance(hooks, dict) or not all(isinstance(groups, list) for groups in hooks.values()):
        raise Stop("its hooks are not in the known form")
    for groups in hooks.values():
        for group in groups:
            ours = [is_ours(hook) for hook in (group.get("hooks") if isinstance(group, dict) else None) or []]
            if any(ours) and not all(ours):
                raise Stop("one of our hooks was moved into an entry with others; take it out by hand first")
    return data


def is_ours(hook) -> bool:
    return isinstance(hook, dict) and bool(OURS.fullmatch(str(hook.get("command", ""))))


def own(group) -> bool:
    return isinstance(group, dict) and bool(group.get("hooks")) and all(is_ours(h) for h in group["hooks"])


def parts(text: str, start: int) -> tuple[list[tuple], int]:
    """(name or number, start, value start, end) of each member of the object or array at `start`, and its last character."""
    space, decode = re.compile(r"[ \t\r\n]*"), json.JSONDecoder().raw_decode
    named, at, found = text[start] == "{", space.match(text, start + 1).end(), []
    while text[at] not in "]}":
        begin, name = at, len(found)
        if named:
            name, at = decode(text, at)
            at = space.match(text, space.match(text, at).end() + 1).end()
        value = at
        _, at = decode(text, at)
        found.append((name, begin, value, at))
        at = space.match(text, at).end()
        if text[at] == ",":
            at = space.match(text, at + 1).end()
    return found, at


def find(text: str, *names) -> int:
    """Where the value under these names starts, or -1."""
    at = len(text) - len(text.lstrip(" \t\r\n"))
    for name in names:
        at = next((value for n, _, value, _ in parts(text, at)[0] if n == name), -1)
        if at < 0:
            break
    return at


def add(text: str, start: int, written: str) -> str:
    """Append a member to the object or array at `start`, laid out like its neighbours."""
    members, close = parts(text, start)
    if not members:  # directly after the bracket, which `drop` recognises
        return text[:start + 1] + written + text[start + 1:]
    end, begin = members[-1][3], members[-1][1]
    before = re.search(r"\s*$", text[start + 1:members[0][1]] if len(members) == 1 else text[members[-2][3] + 1:begin])[0]
    line = before if "\n" in before else " "
    return text[:end] + "," + line + written.replace("\n", line if "\n" in line else "\n") + text[end:]


def drop(text: str, start: int, number: int) -> str:
    members, _ = parts(text, start)
    _, begin, _, end = members[number]
    if number:
        return text[:members[number - 1][3]] + text[end:]
    return text[:begin] + text[members[1][1] if len(members) > 1 else end:]


def begun(text: str, start: int) -> bool:
    """Whether a list or object that holds only our entries began with them: one that was there has them right behind its bracket."""
    return text[start + 1].isspace()


def switched_off(text: str) -> str:
    data = parse(text)
    whole = "hooks" in data and begun(text, find(text, "hooks"))
    for event, groups in data.get("hooks", {}).items():
        if groups and all(own(g) for g in groups) and begun(text, find(text, "hooks", event)):
            text = drop(text, find(text, "hooks"), [n for n, *_ in parts(text, find(text, "hooks"))[0]].index(event))
            continue
        for number in reversed([n for n, group in enumerate(groups) if own(group)]):
            text = drop(text, find(text, "hooks", event), number)
    if whole and data["hooks"] and not parts(text, find(text, "hooks"))[0]:
        root = find(text)
        text = drop(text, root, [n for n, *_ in parts(text, root)[0]].index("hooks"))
    return text


def switched_on(text: str, wanted: dict) -> str:
    text = switched_off(text)
    for event, group in wanted.items():
        data, item = parse(text), json.dumps(group, ensure_ascii=False)
        if event in data.get("hooks", {}):
            text = add(text, find(text, "hooks", event), item)
        elif "hooks" in data:
            text = add(text, find(text, "hooks"), f"{json.dumps(event)}: [\n{item}]")
        else:
            text = add(text, find(text), f'"hooks": {{\n{json.dumps(event)}: [\n{item}]}}')
    return text


# --- The settings files -------------------------------------------------------------

def checkout(given: str | None) -> Path:
    """The lasting folder the hooks start from; this file may run from a copy that is deleted afterwards."""
    command = shutil.which("agentops")
    for folder in [given] if given else [command and Path(command).resolve().parents[1], Path(__file__).resolve().parents[2]]:
        if folder and (Path(folder) / HOOK).is_file() and (given or (Path(folder) / ".git").is_dir()):
            return Path(folder).resolve()
    raise Stop(f"no lasting agentops folder with {HOOK} was found; update it (git pull) or name one with --checkout")


def entries(folder: Path, events: dict) -> dict:
    command = f"python3 -SE {shlex.quote(str(folder / HOOK))} 2>/dev/null || true"
    if not OURS.fullmatch(command):
        raise Stop(f"the folder name {folder} can't be used in a hook")
    hook = {"hooks": [{"type": "command", "command": command, "timeout": 3}]}
    return {event: {"matcher": matcher, **hook} if matcher else hook for event, matcher in events.items()}


class Settings:
    def __init__(self, tool: str, folder: Path | None):
        self.tool = tool
        self.title, variable, usual, name, self.events = TOOLS[tool]
        home = Path(os.environ.get(variable) or Path.home() / usual)
        self.path, self.wanted = home / name, entries(folder, self.events) if folder else {}
        self.installed = home.is_dir()
        self.raw, self.text = None, "{}\n"
        if self.installed and os.path.lexists(self.path):
            try:
                self.path = self.path.resolve(strict=True)
                if not stat.S_ISREG(self.path.stat().st_mode):
                    raise Stop("it is not a file")
                self.raw = self.path.read_bytes()
                self.text = self.raw.decode()
                self.data = parse(self.text)
            except OSError as exc:
                raise Stop(f"{self.path}: {exc.strerror}") from None
            except UnicodeDecodeError:
                raise Stop(f"{self.path}: it is not UTF-8 text") from None
            except Stop as exc:
                raise Stop(f"{self.path}: {exc}") from None
        else:
            self.data = {}

    @property
    def scrap(self) -> str:
        return f".{self.path.name}.agentops-undo-"

    def tidy(self) -> None:
        """Remove what a killed run left behind."""
        for name in os.listdir(self.path.parent):
            if name.startswith(self.scrap):
                (self.path.parent / name).unlink(missing_ok=True)

    def present(self) -> dict:
        found = {event: [g for g in groups if own(g)] for event, groups in self.data.get("hooks", {}).items()}
        return {event: groups for event, groups in found.items() if groups}

    @property
    def on(self) -> bool:
        return self.present() == {event: [group] for event, group in self.wanted.items()}

    def changed(self, action: str) -> str:
        """The new text, after checking that only our entries differ and that `off` leads back."""
        off = switched_off(self.text)
        new = off if action == "off" else self.text if self.on else switched_on(self.text, self.wanted)
        others = {event: [g for g in groups if not own(g)] for event, groups in self.data.get("hooks", {}).items()}
        expected = {event: groups for event, groups in others.items() if groups}
        after = parse(new)
        rest = {event: [g for g in groups if not own(g)] for event, groups in after.pop("hooks", {}).items()}
        if ({event: groups for event, groups in rest.items() if groups} != expected
                or after != {k: v for k, v in self.data.items() if k != "hooks"} or switched_off(new) != off):
            raise Stop(f"{self.path}: the change could not be made without touching other settings")
        return new

    def write(self, new: str) -> Path | None:
        """Keep a copy, then replace the file in one step, if it is still what was read."""
        copy = None
        mode = stat.S_IMODE(self.path.stat().st_mode) if self.raw is not None else 0o600
        fd, temporary = tempfile.mkstemp(dir=self.path.parent, prefix=self.scrap)
        try:
            with os.fdopen(fd, "wb") as handle:
                os.fchmod(fd, mode)
                handle.write(new.encode())
                handle.flush()
                os.fsync(handle.fileno())
            if self.raw is not None:
                state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "agentops/settings-copies"
                state.mkdir(parents=True, exist_ok=True, mode=0o700)
                copy = state / f"{self.tool}-{self.path.name}.{time.strftime('%Y%m%dT%H%M%S')}-{time.time_ns() % 10**9:09d}"
                with open(os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as handle:
                    handle.write(self.raw)
                    handle.flush()
                    os.fsync(handle.fileno())
            if (self.path.read_bytes() if os.path.lexists(self.path) else None) != self.raw:
                raise Stop(f"{self.path} was changed by another program just now; nothing was changed. Try again")
            os.replace(temporary, self.path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        return copy


# --- The command --------------------------------------------------------------------

def person(ask: str) -> bool:
    from operator_todo.screen import agent_session, is_terminal
    if marker := agent_session():
        raise Stop(f"this is for the user; this session is marked as an agent's ({marker}). --dry-run works")
    if not is_terminal():
        raise Stop("this needs a terminal, because it asks once. --dry-run works without")
    return input(ask).strip().lower() in ("y", "yes")


def run(args) -> int:
    try:
        return go(args)
    except Stop as exc:
        print(f"error: {exc}", file=sys.stderr)
    except OSError as exc:
        print(f"error: {exc.filename or ''}: {exc.strerror}", file=sys.stderr)
    return 1


def go(args) -> int:
    folder = checkout(args.checkout) if args.action != "off" else None
    every = [Settings(tool, folder) for tool in ([args.tool] if args.tool else TOOLS)]
    there = [s for s in every if s.installed]
    for s in every:
        if not s.installed:
            print(f"{s.title}: not set up here ({s.path.parent} is missing), left out")
    if not there:
        raise Stop("neither tool is set up here" if not args.tool else "nothing to do")
    if args.action in ("status", "check"):
        for s in there:
            here = s.present()
            print(f"{s.title}: {'on' if s.on else 'off' if not here else 'only partly on, or from another folder'} ({s.path})"
                  + (" - but disableAllHooks is set there" if s.data.get("disableAllHooks") else ""))
        on = all(s.on and not s.data.get("disableAllHooks") for s in there)
        print("agentops undo is switched " + ("on" if on else "off, or not on everywhere"))
        return 0 if on or args.action == "status" else 10
    if not args.dry_run:
        for s in there:
            s.tidy()
    plans = [(s, s.changed(args.action)) for s in there]
    changes = [(s, new) for s, new in plans if new != s.text]
    for s, new in plans:
        if new == s.text:
            print(f"{s.title}: already {args.action}, nothing to change in {s.path}")
            continue
        was, will = s.present(), {e: [g for g in groups if own(g)] for e, groups in parse(new).get("hooks", {}).items()}
        print(f"{s.title}: {s.path}")
        for sign, shown in (("-", was), ("+", will)):
            for event, groups in shown.items():
                for group in groups:
                    print(f"  {sign} {event}: {json.dumps(group)}")
        print(f"  everything else stays byte for byte ({len(s.text.encode())} -> {len(new.encode())} bytes)")
    if changes and args.action == "on":
        print(KNOW)
    if not changes or args.dry_run:
        if changes:
            print("Nothing was changed (--dry-run).")
        return 0
    if not person(f"Write {'this file' if len(changes) == 1 else 'these files'}? A copy is kept first. [y/N] "):
        print("Nothing was changed.")
        return 1
    for s, new in changes:
        copy = s.write(new)
        print(f"● {s.title}: switched {args.action}" + (f"; the file before is in {copy}" if copy else ""))
    if args.action == "on":
        if any(s.tool == "codex" for s, _ in changes):
            print("next, once in Codex: /hooks, and trust the 6 entries with turn_undo. Until then Codex ignores them.")
        print("Sessions that are open now may need a restart. Back: agentops undo switch off")
    else:
        if any(s.tool == "codex" and any(own(a) and not own(b) for groups in s.data["hooks"].values()
                                         for a, b in zip(groups, groups[1:])) for s, _ in changes):
            print("Codex counts hooks by position, so it may ask to trust the ones after ours again: /hooks")
        print("Saved turns stay until they expire. On again: agentops undo switch on")
    return 0
