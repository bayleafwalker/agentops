#!/usr/bin/env python3
"""Start and end of the day for `agentops workbench`: save, resume, new and wrap.

Not a command of its own. ``save`` runs from a timer and records, per desktop session
(one Hyprland instance), every thread that had a window: when it was last seen open and
on which workspace. ``resume`` reads the earlier records. Because each thread keeps its
own last-seen time, closing the windows one by one before shutting down, a crash and a
save halfway through a shutdown all leave the same usable record. A desktop session in
which nothing was resumed does not hide the one before it.

Records: ``$XDG_STATE_HOME/agentops/workbench/<started>-<instance>.json``.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable, Mapping

import workbench as wb
from workbench_codex import recent
from workbench_desk import Desk, Window

# Threads open this close to the end of the desktop session are preselected.
EVENING_SECONDS = 45 * 60
KEEP_RECORDS = 14
MORE_CODEX = 8  # Codex threads offered unticked because no window is on record for them
LOOK_BACK = 3  # earlier desktop sessions to look through, until one that resumed
SKIP_FOLDERS = re.compile(r"^/(tmp|var/tmp|nix)(/|$)|\.worktrees(/|$)|/worktrees/|/_wt(/|$)")


class Day:
    def __init__(self, stores: wb.Stores, desk: Desk, menu: list[str], now: float, home: str,
                 env: Mapping[str, str], *, dry_run: bool = False,
                 run: Callable[..., subprocess.CompletedProcess] = subprocess.run):
        self.stores, self.desk, self.menu, self.now, self.home = stores, desk, menu, now, home
        self.env, self.dry_run, self.run = env, dry_run, run
        state = Path(env.get("XDG_STATE_HOME") or Path(home) / ".local/state")
        self.records = state / "agentops" / "workbench"

    # --- Record -------------------------------------------------------------

    def record_path(self) -> Path:
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", self.desk.instance)
        existing = sorted(self.records.glob(f"*-{safe}.json"))
        return existing[-1] if existing else self.records / f"{int(self.now):012d}-{safe}.json"

    @staticmethod
    def load(path: Path) -> dict:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data.get("threads"), dict) else {"threads": {}}
        except (OSError, ValueError, AttributeError):
            return {"threads": {}}

    def write(self, path: Path, data: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".{os.getpid()}.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps(data, indent=1))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)

    def save(self, wrapped: set[str] = frozenset()) -> int:
        """Threads with a window now are seen open now; ``wrapped`` ones were closed as finished."""
        path = self.record_path()
        data = self.load(path)
        for w in self.desk.windows():
            data["threads"][w.key] = {"seen": self.now, "workspace": w.workspace}
        maybe: dict[str, set[str]] = {}
        for u in self.desk.unsure:  # it is one of these, so none gets ticked
            for key in u.candidates:
                maybe.setdefault(key, set()).add(u.workspace)
        for key, at in maybe.items():
            if data["threads"].get(key, {"unsure": True}).get("unsure"):
                # Windows on several workspaces: no telling which one was this thread's.
                data["threads"][key] = {"seen": self.now, "workspace": at.pop() if len(at) == 1 else "", "unsure": True}
        for key in wrapped:
            data["threads"].setdefault(key, {"seen": self.now})["wrapped"] = True
        return self.store(path, data)

    def resumed(self, started: list[tuple[str, str | None]]) -> None:
        """The user has chosen what to go on with: what was not chosen is not offered again."""
        path = self.record_path()
        data = self.load(path)
        for key, workspace in started:
            data["threads"].setdefault(key, {"seen": self.now, "workspace": workspace or ""})
        data["resumed"] = True
        self.store(path, data)

    def store(self, path: Path, data: dict) -> int:
        if not data["threads"] and not data.get("resumed"):
            return 0  # nothing yet: leave the last real record the newest
        data["seen"] = self.now
        self.write(path, data)
        for old in sorted(self.records.glob("*.json"))[:-KEEP_RECORDS]:
            old.unlink(missing_ok=True)
        return 0

    def last(self) -> list[tuple[wb.Thread, dict, bool]]:
        """(thread, its record, preselected) from the earlier desktop sessions, without
        the threads that are open now or can no longer be opened."""
        mine = self.record_path()
        today = self.load(mine)
        chosen = bool(today.get("resumed"))  # already asked today
        rows, looked, started = {}, 0, None
        for path in sorted(self.records.glob("*.json"), reverse=True):
            data = self.load(path)
            found = {k: r for k, r in data["threads"].items() if isinstance(r, dict)}
            if path == mine or not (found or data.get("resumed")):
                continue  # nothing was open in it, or it cannot be read
            if looked == 0:
                started = int(path.name.split("-")[0])
            end = max((r.get("seen", 0) for r in found.values()), default=0)
            for key, r in found.items():
                late = r.get("seen", 0) >= end - EVENING_SECONDS and not (r.get("wrapped") or r.get("unsure") or chosen)
                if looked == 0 or late:  # of older sessions only what was still going on
                    rows.setdefault(key, {**r, "late": late})
                else:
                    rows.setdefault(key, None)
            looked += 1
            if data.get("resumed") or looked == LOOK_BACK:
                break
        known = {*rows, *today["threads"]}
        rows = {k: r for k, r in rows.items() if r}
        if started is not None:
            rows.update((key, {"more": True, "late": False}) for key in self.more_codex(started, known))
        if not rows:
            return []
        open_now, ids = set(self.desk.threads()), {}
        for key in rows:
            try:
                tool, tid = wb.parse_key(key)
            except ValueError:
                continue
            ids.setdefault(tool, set()).add(tid)
        found = [t for t in wb.collect(self.stores, ids=ids, now=self.now)
                 if t.key in rows and t.key not in open_now and t.folder and os.path.isdir(t.folder)]
        out = [(t, rows[t.key], rows[t.key]["late"]) for t in found]
        return sorted(out, key=lambda r: (not r[2], bool(r[1].get("more")), str(r[1].get("workspace", "")), -r[0].updated))

    def more_codex(self, since: float, known: set[str]) -> list[str]:
        """Codex terminal threads used since then of which no window was recorded."""
        try:
            found = recent(self.stores.codex, since, MORE_CODEX + len(known))
        except Exception:  # noqa: BLE001 - an extra; the recorded threads must still be offered
            return []
        keys = [t.key for t in wb.collect(self.stores, ids={"codex": found}, now=self.now)]  # newest first
        return [k for k in keys if k not in known][:MORE_CODEX]

    # --- Menus --------------------------------------------------------------

    def ask(self, lines: list[str], prompt: str, row: int = 0, free: bool = False) -> str | None:
        """One line from the menu, None if cancelled. Extra rofi flags only for rofi."""
        cmd = list(self.menu)
        if os.path.basename(cmd[0]) == "rofi":
            cmd = [c for c in cmd if not (free and c == "-no-custom")]
            if "-p" in cmd:
                cmd[cmd.index("-p") + 1] = prompt
            cmd += ["-selected-row", str(row)]
        try:
            proc = self.run(cmd, input="\n".join(lines), text=True, capture_output=True)
        except FileNotFoundError:
            print(f"workbench: menu {cmd[0]} is not installed", file=sys.stderr)
            return None
        choice = proc.stdout.rstrip("\n")
        return choice if proc.returncode == 0 and choice.strip() else None

    def checklist(self, rows: list[tuple[str, bool]], go: Callable[[int], str], prompt: str) -> list[int] | None:
        """Toggle rows with Enter; the first row acts on the ticked ones. None if cancelled."""
        ticked = [on for _, on in rows]
        at = 0
        while True:
            lines = [go(sum(ticked))] + [f"{'[x]' if on else '[  ]'} {text}" for (text, _), on in zip(rows, ticked)]
            choice = self.ask(lines, prompt, at)
            if choice is None or choice not in lines:
                return None
            at = lines.index(choice)
            if at == 0:
                return [i for i, on in enumerate(ticked) if on]
            ticked[at - 1] = not ticked[at - 1]

    def actions(self) -> dict[str, Callable[[], int]]:
        """Rows on top of the thread menu, only those that would do something."""
        out: dict[str, Callable[[], int]] = {}
        rows = self.last()
        ready = sum(on for _, _, on in rows)
        asked = self.load(self.record_path()).get("resumed")
        loose = 0 if asked else sum(bool(r.get("more") or r.get("unsure")) for _, r, _ in rows)
        if ready or loose:
            counts = [f"{ready} thread{'s' * (ready != 1)}"] if ready else []
            counts += [f"{loose}{' more' * bool(ready)} from Codex to pick from"] if loose else []
            out[f"▶  Resume where you left off  ·  {', '.join(counts)}"] = self.resume
        out["＋  New agent in a project folder"] = lambda: self.new(None, None)
        if self.desk.windows():
            out["■  Wrap up  ·  close what is done"] = self.wrap
        for u in self.desk.unsure:
            todo = "Enter shows it, then /rename in Codex" if u.candidates else "Enter shows it"
            out[f"?  Unknown Codex window: {todo}  ·  workspace {u.workspace or '?'}  ·  {u.why}  ·  "
                f"{u.address[-6:]}"] = lambda address=u.address: self.look(address)
        return out

    def look(self, address: str) -> int:
        if self.dry_run:
            print(f"would focus {address}")
        else:
            self.desk.focus(address)
        return 0

    # --- Resume -------------------------------------------------------------

    def resume(self, ask: bool = True) -> int:
        rows = self.last()
        if not rows:
            print("workbench: nothing to resume from an earlier desktop session")
            return 1
        picked = [i for i, (_, _, on) in enumerate(rows) if on]
        if ask:
            chosen = self.checklist([(self.resume_line(t, r), on) for t, r, on in rows],
                                    lambda n: f"▶  Open {n} thread{'s' * (n != 1)}", "resume")
            if chosen is None:
                return 1
            if not chosen and not picked:
                return 1  # Enter on a list without ticks: nothing was decided
            picked = chosen
        started = []
        for i in picked:
            thread, record, _ = rows[i]
            workspace = str(record.get("workspace") or "") or None
            if self.start(wb.launch_command(thread), workspace):
                started.append((thread.key, workspace))
        if not self.dry_run and (started or not picked):
            self.resumed(started)
        return 0 if len(started) == len(picked) else 2

    def resume_line(self, t: wb.Thread, record: dict) -> str:
        where = f"workspace {record['workspace']}" if record.get("workspace") else ""
        if record.get("more"):
            where = "no window on record"
        elif record.get("unsure"):
            where += (", " if where else "") + "or another of the same name"
        parts = [wb.clean(t.title, 60) or "-", t.tool, wb.short_folder(t.folder, self.home), where,
                 "wrapped up" if record.get("wrapped") else wb.state_label(t), t.id[-8:]]
        return "  ·  ".join(p for p in parts if p)

    def start(self, cmd: list[str], workspace: str | None = None) -> bool:
        if self.dry_run:
            print((f"[workspace {workspace}] " if workspace else "") + shlex.join(cmd))
            return True
        try:
            self.desk.launch(shlex.join(cmd), workspace)
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            print(f"workbench: could not start {shlex.join(cmd)}: {exc}", file=sys.stderr)
            return False
        return True

    # --- New ----------------------------------------------------------------

    def folders(self) -> list[str]:
        """Folders of the last month's threads, most used first, then their sibling repositories."""
        used: dict[str, int] = {}
        for t in wb.collect(self.stores, since=self.now - 30 * 86400, now=self.now):
            if t.folder and os.path.isdir(t.folder) and not SKIP_FOLDERS.search(t.folder):
                used[t.folder] = used.get(t.folder, 0) + 1
        out = sorted(used, key=lambda f: (-used[f], f))
        for parent in sorted({os.path.dirname(f) for f in out} - {"/", "/home", os.path.dirname(self.home)}):
            for name in sorted(os.listdir(parent)) if os.access(parent, os.R_OK) else []:
                path = os.path.join(parent, name)
                if path not in used and os.path.exists(os.path.join(path, ".git")) and not SKIP_FOLDERS.search(path):
                    out.append(path)
        return list(dict.fromkeys(out))

    def new(self, folder: str | None, tool: str | None) -> int:
        if not folder:
            folders = self.folders()
            labels = {("~" + f[len(self.home):] if f.startswith(self.home + "/") else f): f for f in folders}
            choice = self.ask(list(labels), "folder", free=True)
            if choice is None:
                return 1
            folder = labels.get(choice, choice.strip())
        folder = os.path.abspath(os.path.expanduser(folder))
        if not os.path.isdir(folder):
            print(f"workbench: no folder {wb.clean(folder, 200)}", file=sys.stderr)
            return 2
        if not tool:
            tools = [t for t in ("claude", "codex", "opencode") if shutil.which(t, path=self.env.get("PATH"))]
            tool = self.ask(tools, os.path.basename(folder) or "agent")
            if tool not in tools:
                return 1
        return 0 if self.start(["kitty", "--directory", folder, tool]) else 2

    # --- Wrap up ------------------------------------------------------------

    def wrap(self) -> int:
        """Offer to close every agent window; only those reported done, with no uncommitted changes, are ticked."""
        windows = self.desk.windows()
        if not windows:
            print("workbench: no agent windows are open")
            return 1
        ids: dict[str, set[str]] = {}
        for w in windows:
            ids.setdefault(w.tool, set()).add(w.session)
        threads = {t.key: t for t in wb.collect(self.stores, ids=ids, now=self.now)}
        self.desk.mark(threads.values())
        dirty = self.dirty({t.folder for t in threads.values() if t.folder})
        rows = []
        for w in windows:
            t = threads.get(w.key)
            # This window's own report; the thread may be open in another one as well.
            state = {"need": "needs you"}.get(w.state or "", w.state) or (t.state if t else "unknown")
            state += "+ci" if t and t.ci else ""
            loose = bool(t and t.folder in dirty)
            # Only on the agent's report: a store that reads idle cannot tell whether
            # something is still running in the background.
            finished = state == "done" and not loose and not w.background
            line = [state + (f": {wb.clean(w.reason, 80)}" if w.reason else ""),
                    wb.clean(t.title, 60) if t else "no messages yet", w.tool,
                    wb.short_folder(t.folder, self.home) if t else "",
                    "uncommitted changes" if loose else "", "still runs something" if w.background else "",
                    w.address[-6:]]
            rows.append((w, "  ·  ".join(p for p in line if p), finished))
        order = {"needs you": 0, "working": 1, "parked": 2}
        rows.sort(key=lambda r: (r[2], order.get(r[1].split("  ·  ")[0].split(":")[0], 3)))
        picked = self.checklist([(text, on) for _, text, on in rows],
                                lambda n: f"■  Close {n} window{'s' * (n != 1)}, leave the rest", "wrap up")
        if picked is None:
            return 1
        folders = {t.key: t.folder for t in threads.values() if t.folder and t.folder not in dirty}
        return self.close([rows[i][0] for i in picked], folders)

    def close(self, windows: list[Window], clean: Mapping[str, str] = {}) -> int:
        """Close them, each only if it is still as the user saw it: the menu may have
        been open for a while. ``clean`` maps threads to folders that had no changes."""
        closed, left = set(), 0
        if not self.dry_run:
            self.save()  # so the record knows their workspaces
        dirty = self.dirty({clean[w.key] for w in windows if w.key in clean})
        for w in windows:
            why = self.desk.closable(w) or ("its folder has uncommitted changes now" if clean.get(w.key) in dirty else None)
            if self.dry_run or why:
                print(f"{w.key}: " + (f"left open: {why}" if why else "would close"))
                left += bool(why)
            elif self.desk.close(w):
                closed.add(w.key)
            else:
                print(f"{w.key}: still open after 5 s", file=sys.stderr)
                left += 1
        if closed:
            self.save(wrapped=closed)
            print(f"closed {len(closed)}")
        return 2 if left else 0

    def dirty(self, folders: set[str]) -> set[str]:
        """Folders with changes git would lose track of; unknown (slow, no repo) counts as clean."""
        jobs = {f: subprocess.Popen(["git", "-C", f, "status", "--porcelain", "--untracked-files=no"],
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                                    env={**self.env, "GIT_OPTIONAL_LOCKS": "0"})
                for f in folders if os.path.isdir(f)}
        out = set()
        for folder, job in jobs.items():
            try:
                if job.communicate(timeout=3)[0].strip():
                    out.add(folder)
            except subprocess.TimeoutExpired:
                job.kill()
                job.communicate()
        return out
