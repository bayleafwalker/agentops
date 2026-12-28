"""Codex windows in `agentops workbench`: the thread behind a window when a daemon runs it.

The layout of the fake (locks, daemon.pid, titles) is what Codex 0.180.0 was seen to do.
"""
import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_workbench import DAY, NOW, folder, home, stores  # noqa: E402,F401
from test_workbench_day import day, fake  # noqa: E402,F401
import workbench as wb  # noqa: E402
import workbench_presence as presence  # noqa: E402

COLS = ("id TEXT, rollout_path TEXT, updated_at INTEGER, source TEXT, cwd TEXT, title TEXT, archived INTEGER, "
        "first_user_message TEXT, name TEXT, originator TEXT, thread_source TEXT, attached_thread_parent_id TEXT")


class Codex:
    """The store, the daemon and the terminal windows of one CODEX_HOME."""

    def __init__(self, fake, stores, home):  # noqa: F811
        self.fake, self.root = fake, stores.codex
        self.alpha, self.beta = folder(home, "alpha"), folder(home, "beta")
        (self.root / "app-server-daemon").mkdir(parents=True)
        self.daemon = fake.process(1, "codex", ["codex", "app-server"])
        (self.root / "app-server-daemon/daemon.pid").write_text(json.dumps({"pid": self.daemon}))
        self.db = sqlite3.connect(self.root / "state_5.sqlite")
        self.db.execute(f"create table threads ({COLS})")

    def thread(self, tid, name, cwd=None, *, loaded=True, by=None, source="vscode", origin="codex-tui",
               title="first words", updated=NOW - 60, kind="user", parent=None, archived=0):
        self.db.execute("insert into threads values (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (tid, "", int(updated), source, cwd or self.alpha, title, archived, title, name, origin, kind, parent))
        self.db.commit()
        if loaded:
            self.load(tid, by)

    def load(self, tid, by=None):
        self.hold(by or self.daemon, self.root / "thread-writer-locks" / f"{tid}.lock")

    def hold(self, pid, path):
        fds = self.fake.proc / str(pid) / "fd"
        fds.mkdir(exist_ok=True)
        (fds / str(len(list(fds.iterdir())))).symlink_to(path)

    def window(self, title, argv=("codex",), root=None, **kw):
        address = self.fake.window("codex", list(argv), **kw)
        self.fake.clients[-1]["title"] = title
        self.hold(self.fake.agent, (root or self.root) / "log/tui/0.1.log")
        (self.fake.proc / str(self.fake.agent) / "cwd").symlink_to(self.alpha)
        return address


@pytest.fixture
def codex(fake, stores, home):  # noqa: F811
    return Codex(fake, stores, home)


@pytest.fixture
def look(fake, stores, home):  # noqa: F811
    """({address: thread id}, the unsure windows) as the workbench sees them now."""
    def now():
        desk = day(fake, stores, home).desk
        return {w.address: w.session for w in desk.windows()}, desk.unsure
    return now


def test_a_fresh_window_is_found_by_its_title(codex, look):
    codex.thread("c-1", "Tidy up")
    codex.thread("c-2", "Tidy up", codex.beta)
    a, b = codex.window("Tidy up | alpha"), codex.window("\u280b Tidy up | beta")
    assert look() == ({a: "c-1", b: "c-2"}, [])


def test_without_the_daemon_the_client_holds_its_threads(codex, look):
    a = codex.window("Same | alpha", ["codex", "--no-daemon"])
    codex.thread("c-own", "Same", by=codex.fake.agent)
    codex.thread("c-daemon", "Same")
    assert look() == ({a: "c-own"}, [])


def test_two_threads_of_one_name_and_folder_are_not_guessed(codex, look):
    codex.thread("c-1", "Same")
    codex.thread("c-2", "Same")
    codex.window("Same | alpha", ["codex", "resume", "c-1"])
    codex.window("Same | alpha")
    found, unsure = look()
    assert found == {} and [u.candidates for u in unsure] == [("codex:c-1", "codex:c-2")] * 2


def test_only_loaded_threads_count(codex, look):
    codex.thread("c-open", "Same")
    codex.thread("c-last-week", "Same", loaded=False)
    codex.thread("c-desktop", "Same", loaded=False, origin="Codex Desktop")  # its own server has it
    a = codex.window("Same | alpha")
    assert look() == ({a: "c-open"}, [])


def test_a_desktop_thread_loaded_in_the_terminal_too_is_a_candidate(codex, look):
    codex.thread("c-1", "Same")
    codex.thread("c-app", "Same", origin="Codex Desktop")
    codex.window("Same | alpha")
    found, unsure = look()
    assert found == {} and len(unsure[0].candidates) == 2


def test_the_window_follows_a_rename_and_a_switch(codex, look, fake):  # noqa: F811
    codex.thread("c-1", "Before")
    codex.thread("c-2", "Other")
    a = codex.window("Before | alpha", ["codex", "resume", "c-1"])
    codex.db.execute("update threads set name = 'After' where id = 'c-1'")
    codex.db.commit()
    fake.clients[-1]["title"] = "After | alpha"
    assert look() == ({a: "c-1"}, [])
    fake.clients[-1]["title"] = "Other | alpha"  # /resume in the client; c-1 is still loaded
    assert look() == ({a: "c-2"}, [])
    codex.load("c-new")  # /new: loaded, no row yet
    fake.clients[-1]["title"] = "alpha"
    assert look() == ({}, [])


def test_an_unnamed_thread(codex, look):
    codex.thread("c-1", None)
    a = codex.window("alpha")
    assert look() == ({a: "c-1"}, [])
    codex.load("c-new")  # a new thread anywhere may be the one that shows only its folder
    found, unsure = look()
    assert found == {} and unsure[0].candidates == ("codex:c-1",)


@pytest.mark.parametrize("name, title", [
    ("a | b", "a | b | alpha"),
    ("x | alpha", "x | alpha | alpha"),
    ("two   spaces\u200d", "two spaces | alpha"),
    ("w" * 60, "w" * 45 + "... | alpha"),
    ("Plan", "[ ! ] Action Required | Plan | alpha"),
])
def test_titles_as_codex_writes_them(codex, look, name, title):
    codex.thread("c-1", name)
    codex.thread("c-2", "b")
    a = codex.window(title)
    assert look() == ({a: "c-1"}, [])


def test_the_folder_is_the_repositorys(codex, look):
    os.mkdir(os.path.join(codex.alpha, ".git"))
    os.mkdir(os.path.join(codex.alpha, "deep"))
    codex.thread("c-1", "Fix", os.path.join(codex.alpha, "deep"))
    a = codex.window("Fix | alp...")
    assert look() == ({a: "c-1"}, [])


def test_a_side_chat_stands_for_its_thread(codex, look, stores):  # noqa: F811
    codex.thread("c-1", "Main")
    codex.thread("c-side", "aside", kind="tui_side_chat", parent="c-1")
    a = codex.window("aside | alpha")
    assert look() == ({a: "c-1"}, [])
    assert [t.id for t in wb.collect(stores, now=NOW)] == ["c-1"]


def test_a_title_that_names_nothing_is_said_and_another_home_is_left_alone(codex, look, tmp_path):
    codex.thread("c-1", "Main")
    codex.window("my own title")
    codex.window("Main | alpha", root=tmp_path / "other")
    codex.window("alpha")  # a picker
    found, unsure = look()
    assert found == {} and [(u.candidates, u.why) for u in unsure] == [((), "its title names no open thread")]


def test_a_codex_that_shows_nothing_falls_back_to_its_command_line(codex, look):
    codex.thread("c-1", "Main", loaded=False)
    a = codex.window("Main | alpha", ["codex", "resume", "c-1"])
    codex.window("alpha", ["codex", "resume", "c-1"])  # moved on with /new
    codex.window("Main | alpha", ["codex", "resume", "Main"])  # a name, not an id
    assert look() == ({a: "c-1"}, [])


def test_a_report_counts_only_for_the_thread_on_screen(codex, fake, stores, home):  # noqa: F811
    codex.thread("c-1", "One")
    codex.thread("c-2", "Two")
    a, b = codex.window("One | alpha"), codex.window("[ . ] Action Required | Two | alpha")
    fake.report((a, "codex", "c-1", "done", "All in"), (b, "codex", "c-1", "done", "All in"))
    got = {w.session: (w.state, w.reason) for w in day(fake, stores, home).desk.windows()}
    assert got == {"c-1": ("done", "All in"), "c-2": ("need", "waiting for your approval")}


def test_entries_and_names_in_the_list(codex, stores):  # noqa: F811
    codex.thread("c-tui", "Terminal")
    codex.thread("c-app", "Desktop", origin="Codex Desktop")
    codex.thread("c-old", "Before the column", origin=None)
    codex.thread("c-fork", "Fork", title="")
    got = {t.id: (t.entry, t.title) for t in wb.collect(stores, now=NOW)}
    assert got == {"c-tui": ("cli", "Terminal"), "c-app": ("app", "Desktop"),
                   "c-old": ("app", "Before the column"), "c-fork": ("cli", "Fork")}


def test_save_and_resume_with_a_window_that_is_not_certain(codex, fake, stores, home):  # noqa: F811
    codex.thread("c-1", "Clear")
    for tid in ("c-2", "c-3"):
        codex.thread(tid, "Same")
    codex.thread("c-shut", "No window", loaded=False)
    codex.thread("c-app", "App", loaded=False, origin="Codex Desktop")
    codex.thread("c-earlier", "Earlier", loaded=False, updated=NOW - DAY)
    codex.window("Clear | alpha", workspace="2")
    codex.window("Same | alpha", workspace="3")
    today = day(fake, stores, home, now=NOW - 600)
    today.save()
    [row] = [k for k in today.actions() if k.startswith("?")]
    assert row.startswith("?  Unknown Codex window: Enter shows it, then /rename in Codex  ·  workspace 3")
    fake.clients.clear()

    tomorrow = day(fake, stores, home, now=NOW + DAY, instance="two", dry_run=True)
    assert {t.id: (on, r.get("workspace")) for t, r, on in tomorrow.last()} == {
        "c-1": (True, "2"), "c-2": (False, "3"), "c-3": (False, "3"), "c-shut": (False, None)}
    assert "1 thread, 3 more from Codex" in next(iter(tomorrow.actions()))
    assert tomorrow.resume() == 1
    assert ["another of the same name" in x for x in fake.asked[0][1:]] == [False, True, True, False]
    assert "no window on record" in fake.asked[0][-1]


def test_a_thread_told_apart_later_is_saved_for_sure(codex, fake, stores, home):  # noqa: F811
    codex.thread("c-1", "Same")
    codex.thread("c-2", "Same")
    codex.window("Same | alpha")
    d = day(fake, stores, home)
    d.save()
    codex.db.execute("update threads set name = 'Mine' where id = 'c-1'")
    codex.db.commit()
    fake.clients[-1]["title"] = "Mine | alpha"
    d.save()
    saved = d.load(d.record_path())["threads"]
    assert "unsure" not in saved["codex:c-1"] and saved["codex:c-2"]["unsure"]


def test_save_survives_a_broken_codex(codex, fake, stores, home):  # noqa: F811
    codex.load("c-1")
    codex.window("Main | alpha")
    fake.window("claude", session="s-a")
    codex.db.close()
    (stores.codex / "state_5.sqlite").write_bytes(b"not a database" * 100)
    d = day(fake, stores, home)
    assert d.save() == 0 and list(d.load(d.record_path())["threads"]) == ["claude:s-a"]
    assert "cannot be read" in d.desk.notes()[0]


def test_open_and_presence_see_the_window(codex, fake, stores, home, capsys):  # noqa: F811
    codex.thread("c-1", "Main")
    for tid in ("c-2", "c-3"):
        codex.thread(tid, "Same")
    codex.window("Main | alpha")
    codex.window("Same | alpha")
    desk = day(fake, stores, home).desk
    assert wb.open_thread(stores, "codex:c-1", desk=desk) == 0 and "already open" in capsys.readouterr().out
    threads = wb.collect(stores, now=NOW)
    assert desk.mark(threads)
    request = {"days": 7, "limit": 100, "hidden": False, "archived": False}
    rows = presence.snapshot(threads, {"ci-wake": "observed"}, request, NOW, windows_observed=True)["sessions"]
    assert {r["key"]: r["window_open"] for r in rows} == {"codex:c-1": True, "codex:c-2": None, "codex:c-3": None}


def test_the_command_line_never_beats_the_title(codex, look):
    codex.thread("c-old", None, loaded=False)
    codex.window("Other work | beta", ["codex", "--remote", "unix://x", "resume", "c-old"])
    codex.window("Other work | beta", ["codex", "resume", "c-old"])
    a = codex.window("alpha", ["codex", "resume", "c-old"])
    assert look() == ({a: "c-old"}, [])


def test_an_unnamed_thread_of_another_folder_is_not_it(codex, look):
    codex.thread("c-1", None, codex.beta)
    codex.window("alpha")
    assert look() == ({}, [])


@pytest.mark.parametrize("name, title", [(None, "alpha"), ("Same", "Same | alpha")])
def test_a_subagent_that_fits_too_is_a_tie(codex, look, name, title):
    codex.thread("c-1", name)
    codex.thread("c-sub", name, source='{"subagent":{}}')
    codex.window(title)
    found, unsure = look()
    assert found == {} and [u.candidates for u in unsure] == [("codex:c-1",)]


@pytest.mark.parametrize("shown", ["Fix", "Fix test"])
def test_a_shorter_name_is_not_a_shortened_one(codex, look, shown):
    codex.thread("c-1", "Fix tests")
    codex.window(f"{shown} | alpha")
    found, unsure = look()
    assert found == {} and [u.candidates for u in unsure] == [()]


def test_locks_of_another_home_do_not_count(codex, look, tmp_path):
    codex.thread("c-other", "Else")
    codex.thread("c-1", "Main", loaded=False)
    codex.hold(codex.daemon, tmp_path / "other/thread-writer-locks/c-1.lock")
    codex.window("Main | alpha")
    assert look()[0] == {}


@pytest.mark.parametrize("remote", [["--remote", "unix://x"], ["--remote=unix://x"]])
def test_a_remote_client_does_not_show_the_local_daemons_threads(codex, look, remote):
    codex.thread("c-1", "Main")
    codex.window("Main | alpha", ["codex", *remote])
    assert look() == ({}, [])


def test_an_uncertain_look_keeps_what_was_certain(codex, fake, stores, home):  # noqa: F811
    codex.thread("c-1", "Same")
    codex.window("Same | alpha", workspace="2")
    d = day(fake, stores, home)
    d.save()
    before = d.load(d.record_path())["threads"]["codex:c-1"]
    codex.thread("c-2", "Same")
    day(fake, stores, home, now=NOW + 60).save()
    saved = d.load(d.record_path())["threads"]
    assert saved["codex:c-1"] == before and saved["codex:c-2"]["unsure"]


def test_uncertain_windows_on_two_workspaces_claim_neither(codex, fake, stores, home):  # noqa: F811
    codex.thread("c-1", "Same")
    codex.thread("c-2", "Same")
    codex.window("Same | alpha", workspace="3")
    codex.window("Same | alpha", workspace="4")
    d = day(fake, stores, home, now=NOW - 600)
    d.save()
    assert [r["workspace"] for r in d.load(d.record_path())["threads"].values()] == ["", ""]


def test_enter_without_ticks_leaves_the_resume_row(codex, fake, stores, home):  # noqa: F811
    codex.thread("c-1", "Same")
    codex.thread("c-2", "Same")
    codex.window("Same | alpha")
    day(fake, stores, home, now=NOW - 600).save()
    fake.clients.clear()
    today = day(fake, stores, home, instance="two")
    fake.answers = ["Open 0 threads"]
    assert today.resume() == 1 and fake.evals == []
    assert next(iter(today.actions())) == "▶  Resume where you left off  ·  2 from Codex to pick from"
