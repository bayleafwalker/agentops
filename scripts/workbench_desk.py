#!/usr/bin/env python3
"""Hyprland side of `agentops workbench`: which thread is open in which window, focus, launch, close.

Not a command of its own. Which thread a terminal window holds comes from, in order:

* ``$XDG_RUNTIME_DIR/agent-glow-windows.json``, where agent-glow (gitops-nixos) keeps
  what each agent's hooks reported: session, state and reason;
* the process tree under the window: Claude Code's ``~/.claude/sessions/<pid>.json``
  names the session of a running process, and the command line of ``opencode --session
  <id>`` names its own;
* for Codex, whose hooks and threads live in a daemon away from the window, its title and
  the threads that are loaded: see workbench_codex.py. A window it cannot tell goes to
  ``Desk.unsure`` instead of getting a guessed thread.

A report counts only while an agent of its kind still runs under the window: the shell
it was started from may have moved on to something else.
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Mapping

TERMINAL = "kitty"
AGENTS = {"claude": "claude", "codex": "codex", "opencode": "opencode", ".opencode-wrapp": "opencode",
          "opencode-unsand": "opencode"}
SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


@dataclass
class Window:
    address: str
    pid: int
    workspace: str
    tool: str
    session: str
    says: str | None = None  # new, working, need, done, parked, interrupted
    reason: str | None = None
    background: bool = False  # something the agent started still runs, whatever it says
    busy: bool = False  # in a turn right now, by the agent's own account

    @property
    def state(self) -> str | None:
        """What to believe: a turn that runs beats a report that it ended."""
        return "working" if self.busy and self.says != "need" else self.says

    @property
    def key(self) -> str:
        return f"{self.tool}:{self.session}"


@dataclass
class Unsure:
    """A window with a thread in it, but which one cannot be told."""
    address: str
    workspace: str
    candidates: tuple[str, ...]  # thread keys, if it is one of these
    why: str


def hyprctl(env: Mapping[str, str]) -> Callable[..., str]:
    def call(*args: str) -> str:
        proc = subprocess.run(["hyprctl", *args], env=dict(env), text=True, capture_output=True, timeout=10)
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr.strip() or proc.stdout.strip() or f"hyprctl {args[0]} failed")
        return proc.stdout
    return call


def asks_approval(title: str) -> bool:
    return re.match(r"\[ [!.] \] Action Required", title) is not None  # Codex


def lua(text: str) -> str:
    """A Lua string literal; every byte escaped, so nothing in it is syntax."""
    return '"' + "".join(f"\\{b:03d}" for b in text.encode()) + '"'


class Desk:
    def __init__(self, call: Callable[..., str], runtime: Path, claude: Path, instance: str,
                 proc: Path = Path("/proc"), codex: Path | None = None):
        self.call, self.runtime, self.claude, self.instance, self.proc = call, runtime, claude, instance, proc
        self.codex = codex or claude.parent / ".codex"
        self.unsure: list[Unsure] = []  # as of the last windows()

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "Desk | None":
        """The desktop this runs in, or the newest one when run from a timer; None without."""
        runtime = Path(env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
        instance = env.get("HYPRLAND_INSTANCE_SIGNATURE", "")
        if not (runtime / "hypr" / instance / ".socket.sock").exists() or not instance:
            socks = sorted((runtime / "hypr").glob("*/.socket.sock"), key=lambda p: p.stat().st_mtime)
            if not socks:
                return None
            instance = socks[-1].parent.name
        home = Path(env.get("HOME") or Path.home())
        return cls(hyprctl({**env, "XDG_RUNTIME_DIR": str(runtime), "HYPRLAND_INSTANCE_SIGNATURE": instance}),
                   runtime, Path(env.get("CLAUDE_CONFIG_DIR") or home / ".claude"), instance,
                   codex=Path(env.get("CODEX_HOME") or home / ".codex"))

    # --- What is open -------------------------------------------------------

    def clients(self) -> list[dict]:
        return [c for c in json.loads(self.call("clients", "-j")) if c.get("class") == TERMINAL]

    def reported(self) -> dict[str, dict]:
        try:
            rows = json.loads((self.runtime / "agent-glow-windows.json").read_text(encoding="utf-8"))["windows"]
            return {r["address"]: r for r in rows}
        except (OSError, ValueError, KeyError, TypeError):
            return {}  # agent-glow is off, or older than this file

    def windows(self) -> list[Window]:
        """The terminal windows that hold an agent thread."""
        clients = self.clients()
        reported, children, found = self.reported(), self.children(), []
        shared = [c["pid"] for c in clients]
        look, self.unsure = None, []
        for c in clients:
            report = reported.get(c["address"]) or {}
            agents = list(self.agents_under(c["pid"], children))
            running = next((a for a in agents if a[0] == report.get("tool")), None)
            if not running:
                report = {}
                running = agents[0] if agents and shared.count(c["pid"]) == 1 else None
            if not running:
                continue
            tool, pid, argv = running
            session = report.get("session") or self.session_of(tool, pid, argv)
            title, workspace = c.get("title") or "", str((c.get("workspace") or {}).get("name", ""))
            if tool == "codex":
                look = look or self.look_at_codex()
                match = look(pid, argv, title, session)
                if match.why:
                    self.unsure.append(Unsure(c["address"], workspace,
                                              tuple(f"codex:{i}" for i in match.candidates), match.why))
                session = match.session
                if report.get("session") != session:  # none, or about the thread that was here before
                    report = {"kind": "need", "reason": "waiting for your approval"} if asks_approval(title) else {}
            if session and SESSION_ID.match(session):
                found.append(Window(c["address"], c["pid"], workspace, tool, session, report.get("kind"),
                                    report.get("reason"), report.get("background") is True,
                                    self.in_turn(tool, pid, title)))
        return found

    def look_at_codex(self) -> Callable:
        """workbench_codex's match(), except that no trouble with Codex reaches the other windows."""
        from workbench_codex import Codex, Match
        codex = Codex(self.codex, self.proc)

        def look(*args) -> Match:
            try:
                return codex.match(*args)
            except Exception as exc:  # noqa: BLE001 - its store and files are not ours and may change
                return Match(None, (), f"Codex's records cannot be read ({type(exc).__name__})")
        return look

    def notes(self) -> list[str]:
        """What to tell the user about the windows of the last look that have no known thread."""
        return [f"the Codex window on workspace {u.workspace or '?'} has no known thread: {u.why}" for u in self.unsure]

    def threads(self) -> dict[str, Window]:
        return {w.key: w for w in self.windows()}

    def mark(self, threads: Iterable) -> bool:
        """Note on each listed thread the window it is open in."""
        try:
            open_now = self.threads()
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError):
            return False
        maybe = {key for u in self.unsure for key in u.candidates}
        for t in threads:
            w = open_now.get(t.key)
            t.maybe = not w and t.key in maybe
            if w:
                t.window, t.reason = w.address, w.reason
                t.says = w.state if w.state in ("working", "need", "done", "parked") else None
        return True

    def children(self) -> dict[int, list[int]]:
        out: dict[int, list[int]] = {}
        for stat in self.proc.glob("[0-9]*/stat"):
            try:
                ppid = int(stat.read_text(errors="replace").rpartition(")")[2].split()[1])
            except (OSError, ValueError, IndexError):
                continue
            out.setdefault(ppid, []).append(int(stat.parent.name))
        return out

    def agents_under(self, pid: int, children: Mapping[int, list[int]]) -> Iterable[tuple[str, int, list[str]]]:
        """(tool, pid, command line) of the agents in this window, not of those they started."""
        queue = list(children.get(pid, []))
        while queue:
            at = queue.pop(0)
            try:
                tool = AGENTS.get((self.proc / str(at) / "comm").read_text().strip())
                argv = (self.proc / str(at) / "cmdline").read_text(errors="replace").split("\0")
            except OSError:
                continue
            if tool:
                yield tool, at, argv
            else:
                queue.extend(children.get(at, []))

    def in_turn(self, tool: str, pid: int, title: str) -> bool:
        if tool == "claude":
            return self.claude_process(pid).get("status") == "busy"
        return "\u2800" <= title[:1] <= "\u28ff"  # Codex's spinner

    def claude_process(self, pid: int) -> dict:
        try:
            data = json.loads((self.claude / "sessions" / f"{pid}.json").read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def session_of(self, tool: str, pid: int, argv: list[str]) -> str | None:
        if tool == "claude":
            session = self.claude_process(pid).get("sessionId")
            return session if isinstance(session, str) else None
        flags = ("resume",) if tool == "codex" else ("--session", "-s")
        return next((b for a, b in zip(argv, argv[1:]) if a in flags and SESSION_ID.match(b)), None)

    # --- Acting on it -------------------------------------------------------

    def eval(self, code: str) -> None:
        answer = self.call("eval", code).strip()
        if answer != "ok":
            raise RuntimeError(answer or "Hyprland gave no answer")

    def focus(self, address: str) -> None:
        self.eval(f"hl.dispatch(hl.dsp.focus({{ window = {lua('address:' + address)} }}))")

    def launch(self, cmd: str, workspace: str | None = None) -> None:
        """Run a shell command from Hyprland, so it gets the desktop's environment;
        with a workspace its window opens there without taking the focus."""
        rules = f", {{ workspace = {lua(workspace + ' silent')} }}" if workspace else ""
        self.eval(f"hl.dispatch(hl.dsp.exec_cmd({lua(cmd)}{rules}))")

    def closable(self, window: Window) -> str | None:
        """Why the window must not be closed for the user, or None. kitty quits on
        SIGTERM without asking, so it has to hold this one agent and nothing else, and
        the agent must not have started anything since the user saw ``window``."""
        now = next((w for w in self.windows() if w.address == window.address), None)
        if not now or (now.pid, now.key) != (window.pid, window.key):
            return "it holds something else now"
        if now.state != window.state and now.state in ("working", "need"):
            return "its agent is at work again" if now.state == "working" else "its agent needs you now"
        if sum(c["pid"] == window.pid for c in self.clients()) != 1:
            return "its kitty process has other windows"
        # Every tab and pane is a child on a terminal of its own; kitty's helpers stay on kitty's.
        ttys = {self.terminal_of(child) for child in self.children().get(window.pid, [])}
        if len(ttys - {0, self.terminal_of(window.pid)}) != 1:
            return "its window has other tabs or panes"
        return None

    def terminal_of(self, pid: int) -> int:
        try:
            return int((self.proc / str(pid) / "stat").read_text(errors="replace").rpartition(")")[2].split()[4])
        except (OSError, ValueError, IndexError):
            return 0

    def close(self, window: Window, wait: float = 5.0) -> bool:
        try:
            os.kill(window.pid, signal.SIGTERM)
        except ProcessLookupError:
            return True
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            if not (self.proc / str(window.pid)).exists():
                return True
            time.sleep(0.05)
        return False
