"""`agentops workbench` with a desktop: windows, save, resume, new and wrap.

Hyprland, /proc and the session stores are all built under tmp_path; no window is touched.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_workbench import DAY, NOW, claude_rows, claude_store, codex_store, folder, home, stores  # noqa: E402,F401
import workbench as wb  # noqa: E402
from workbench_day import Day  # noqa: E402
from workbench_desk import Desk, lua  # noqa: E402


class Fake:
    """Hyprland's answers, a /proc and a menu that picks by what a line contains."""

    def __init__(self, tmp_path, home):
        self.runtime, self.proc, self.claude = tmp_path / "run", tmp_path / "proc", home / ".claude"
        self.runtime.mkdir(exist_ok=True)
        self.clients, self.evals, self.asked, self.answers = [], [], [], []
        self.pid = 1000

    def call(self, *args):
        if args[0] == "clients":
            return json.dumps(self.clients)
        self.evals.append(args[1])
        return "ok\n"

    def process(self, ppid, comm, argv=(), tty=0):
        self.pid += 1
        d = self.proc / str(self.pid)
        d.mkdir(parents=True)
        (d / "stat").write_text(f"{self.pid} (a ) b) S {ppid} 1 1 {tty} 1")
        (d / "comm").write_text(comm + "\n")
        (d / "cmdline").write_text("\0".join(argv or [comm]) + "\0")
        return self.pid

    def window(self, comm, argv=(), session=None, workspace="6", tabs=1):
        kitty = self.process(1, ".kitty-wrapped", tty=5)
        self.process(kitty, "kitten", tty=5)
        for tab in range(tabs):
            shell = self.process(kitty, "bash", tty=100 + tab)
        agent = self.process(shell, comm, argv, tty=100)
        if session:
            (self.claude / "sessions").mkdir(parents=True, exist_ok=True)
            (self.claude / "sessions" / f"{agent}.json").write_text(json.dumps({"sessionId": session}))
        address = f"0xabc{kitty}"
        self.clients.append({"address": address, "pid": kitty, "class": "kitty", "workspace": {"name": workspace}})
        return address

    def report(self, *rows):
        (self.runtime / "agent-glow-windows.json").write_text(json.dumps(
            {"windows": [dict(zip(("address", "tool", "session", "kind", "reason"), r)) for r in rows]}))

    def menu(self, cmd, input, text, capture_output):
        lines = input.split("\n")
        self.asked.append(lines)
        want = self.answers.pop(0) if self.answers else None
        line = next((x for x in lines if want is not None and want in x), want or "")
        return subprocess.CompletedProcess(cmd, 0 if want is not None else 1, stdout=line + "\n")


@pytest.fixture
def fake(tmp_path, home, monkeypatch):  # noqa: F811
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    return Fake(tmp_path, home)


def day(fake, stores, home, now=NOW, instance="one", **kw):  # noqa: F811
    desk = Desk(fake.call, fake.runtime, fake.claude, instance, proc=fake.proc)
    return Day(stores, desk, ["menu"], now, str(home), dict(os.environ), run=fake.menu, **kw)


def text_of(code):
    """The evaluated Lua with its \\ddd strings readable."""
    import re
    return re.sub(r"(\\\d{3})+", lambda m: bytes(int(x) for x in m.group(0).split("\\")[1:]).decode(), code)


# --- Windows ----------------------------------------------------------------

def test_windows_are_found_from_reports_and_from_processes(fake, stores, home):  # noqa: F811
    a = fake.window("claude", session="s-a")
    b = fake.window("codex", ["codex", "resume", "c-b"], workspace="2")
    c = fake.window(".opencode-wrapp", ["opencode", "--session", "ses_c"])
    d = fake.window("codex")  # started fresh: only its hooks know the thread
    fake.window("vim")
    fake.report((d, "codex", "c-d", "need", "A or B?"))
    got = {w.address: (w.key, w.workspace, w.says, w.reason) for w in day(fake, stores, home).desk.windows()}
    assert got == {a: ("claude:s-a", "6", None, None), b: ("codex:c-b", "2", None, None),
                   c: ("opencode:ses_c", "6", None, None), d: ("codex:c-d", "6", "need", "A or B?")}


def test_an_agent_started_by_an_agent_is_not_the_windows_thread(fake, stores, home):  # noqa: F811
    fake.window("claude", session="s-a")
    fake.process(fake.pid, "codex", ["codex", "resume", "c-nested"])
    assert [w.key for w in day(fake, stores, home).desk.windows()] == ["claude:s-a"]


def test_open_focuses_a_window_that_is_already_there(fake, stores, home, capsys):  # noqa: F811
    claude_store(stores, "-p", "s-a", claude_rows("s-a", folder(home, "p"), NOW))
    address = fake.window("claude", session="s-a")
    spawned = []
    assert wb.open_thread(stores, "claude:s-a", spawn=spawned.append, desk=day(fake, stores, home).desk) == 0
    assert spawned == [] and f"address:{address}" in text_of(fake.evals[0])
    assert "already open" in capsys.readouterr().out


def test_menu_lines_show_the_report(fake, stores, home):  # noqa: F811
    claude_store(stores, "-p", "s-a", claude_rows("s-a", folder(home, "p"), NOW))
    fake.report((fake.window("claude", session="s-a"), "claude", "s-a", "need", "Which\nregion?"))
    threads = wb.collect(stores, since=0, now=NOW)
    day(fake, stores, home).desk.mark(threads)
    line = wb.menu_line(threads[0], NOW, str(home))
    assert line.startswith("●") and "needs you" in line and "Which region?" in line and line.endswith("claude:s-a")


def test_lua_strings_cannot_be_escaped():
    assert lua('a"]]\n') == '"\\097\\034\\093\\093\\010"'


# --- Save and resume --------------------------------------------------------

def three_threads(stores, home):  # noqa: F811
    for sid in ("s-a", "s-b", "s-c"):
        claude_store(stores, "-p", sid, claude_rows(sid, folder(home, "my proj"), NOW - 60, title=f"Title {sid}"))


def test_resume_reopens_last_evening_on_its_workspaces(fake, stores, home):  # noqa: F811
    three_threads(stores, home)
    for sid, ws in (("s-a", "2"), ("s-b", "6"), ("s-c", "6")):
        fake.window("claude", session=sid, workspace=ws)
    day(fake, stores, home, now=NOW - 5 * 3600).save()
    fake.clients.pop()  # s-c closed in the afternoon
    day(fake, stores, home, now=NOW - 600).save()
    fake.clients.pop()  # then one by one before the shutdown
    day(fake, stores, home, now=NOW - 300).save()
    fake.clients.clear()
    day(fake, stores, home, now=NOW - 240).save()

    today = day(fake, stores, home, now=NOW + DAY, instance="two")
    today.save()  # the timer runs before anything is open
    assert [(t.id, r["workspace"], on) for t, r, on in today.last()] == [
        ("s-a", "2", True), ("s-b", "6", True), ("s-c", "6", False)]
    fake.answers = ["Title s-b", "Open 1 thread"]  # untick one, then go
    assert today.resume() == 0
    assert "Open 2 threads" in fake.asked[0][0]
    [code] = [text_of(e) for e in fake.evals]
    assert f"kitty --directory '{home}/work/my proj' claude --resume s-a" in code and '"2 silent"' in code


def test_resume_leaves_out_what_is_open_and_what_was_wrapped_up(fake, stores, home):  # noqa: F811
    three_threads(stores, home)
    for sid in ("s-a", "s-b", "s-c"):
        fake.window("claude", session=sid)
    day(fake, stores, home, now=NOW - 600).save(wrapped={"claude:s-b"})
    fake.clients[:] = fake.clients[:1]
    rows = day(fake, stores, home, instance="two").last()
    assert {t.id: on for t, _, on in rows} == {"s-c": True, "s-b": False}
    fake.clients.clear()
    assert day(fake, stores, home, instance="two", dry_run=True).resume(ask=False) == 0 and fake.evals == []


def test_a_cancelled_checklist_opens_nothing(fake, stores, home):  # noqa: F811
    three_threads(stores, home)
    fake.window("claude", session="s-a")
    day(fake, stores, home, now=NOW - 600).save()
    fake.clients.clear()
    assert day(fake, stores, home, instance="two").resume() == 1 and fake.evals == []


def test_broken_and_old_records(fake, stores, home):  # noqa: F811
    d = day(fake, stores, home)
    d.records.mkdir(parents=True)
    for i in range(20):
        (d.records / f"{i:012d}-old{i}.json").write_text("not json")
    assert d.last() == []
    fake.window("claude", session="s-a")
    d.save()
    assert len(list(d.records.glob("*.json"))) == 14 and d.record_path().exists()


# --- New --------------------------------------------------------------------

def test_new_offers_used_folders_first_and_takes_a_typed_one(fake, stores, home, monkeypatch):  # noqa: F811
    used, other = folder(home, "used"), folder(home, "other")
    os.mkdir(os.path.join(other, ".git"))
    folder(home, "plain")
    claude_store(stores, "-p", "s-a", claude_rows("s-a", used, NOW))
    monkeypatch.setattr("workbench_day.SKIP_FOLDERS", __import__("re").compile("/skipped"))  # tmp_path is in /tmp
    monkeypatch.setattr("workbench_day.shutil.which", lambda exe, path=None: exe != "opencode" or None)
    fake.answers = ["~/work/used", "codex"]
    assert day(fake, stores, home).new(None, None) == 0
    assert fake.asked == [["~/work/used", "~/work/other"], ["claude", "codex"]]
    assert f"kitty --directory {used} codex" in text_of(fake.evals[0]) and "silent" not in text_of(fake.evals[0])
    fake.answers = ["~/work/plain"]
    assert day(fake, stores, home).new(None, "claude") == 0
    assert day(fake, stores, home).new(str(home / "nope"), "claude") == 2


# --- Wrap up ----------------------------------------------------------------

def test_wrap_ticks_only_reported_done_and_committed(fake, stores, home, monkeypatch):  # noqa: F811
    three_threads(stores, home)
    repo = folder(home, "repo")
    for args in (["init", "-q"], ["config", "user.email", "t@example.invalid"], ["config", "user.name", "t"]):
        subprocess.run(["git", "-C", repo, *args], check=True)
    Path(repo, "f").write_text("1")
    subprocess.run(["git", "-C", repo, "add", "f"], check=True)
    claude_store(stores, "-q", "s-d", claude_rows("s-d", repo, NOW - 60, title="Title s-d"))
    windows = {sid: fake.window("claude", session=sid) for sid in ("s-a", "s-b", "s-c", "s-d")}
    fake.report((windows["s-a"], "claude", "s-a", "done", None), (windows["s-b"], "claude", "s-b", "parked", "CI"),
                (windows["s-d"], "claude", "s-d", "done", None))
    killed = []
    monkeypatch.setattr(Desk, "close", lambda self, w, wait=5.0: killed.append(w.session) or True)
    fake.answers = ["Close 1 window"]
    d = day(fake, stores, home)
    assert d.wrap() == 0 and killed == ["s-a"]
    ticks = {sid: next(x for x in fake.asked[0] if f"Title {sid}" in x) for sid in windows}
    assert ticks["s-a"].startswith("[x]") and all(ticks[s].startswith("[  ]") for s in ("s-b", "s-c", "s-d"))
    assert "parked: CI" in ticks["s-b"] and "uncommitted changes" in ticks["s-d"]
    assert d.load(d.record_path())["threads"]["claude:s-a"]["wrapped"] is True


def test_a_window_with_more_in_it_is_never_closed(fake, stores, home, monkeypatch, capsys):  # noqa: F811
    three_threads(stores, home)
    a, b = fake.window("claude", session="s-a", tabs=2), fake.window("claude", session="s-b")
    fake.report((a, "claude", "s-a", "done", None), (b, "claude", "s-b", "done", None))
    monkeypatch.setattr(Desk, "close", lambda *a, **k: pytest.fail("must not close"))
    d = day(fake, stores, home, dry_run=True)
    fake.answers = ["Close 2 windows"]
    assert d.wrap() == 2
    out = capsys.readouterr().out
    assert "claude:s-a: left open: its window has other tabs or panes" in out and "claude:s-b: would close" in out
    assert not d.records.exists()


def test_menu_rows_act_or_open(fake, stores, home):  # noqa: F811
    three_threads(stores, home)
    fake.window("claude", session="s-a")
    d = day(fake, stores, home)
    assert [k[0] for k in d.actions()] == ["＋", "■"]
    fake.answers = ["Wrap up"]
    threads = wb.collect(stores, since=0, now=NOW)
    assert wb.pick(stores, threads, ["menu"], NOW, str(home), run=fake.menu, actions={"■ Wrap up": lambda: 7}) == 7
