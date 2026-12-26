"""`agentops workbench`: per-tool adapters over synthetic stores, the index, open and pick.

Every store here is built under tmp_path; HOME and the store variables point there, so
no test reads the real home directory.
"""
import hashlib
import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import workbench as wb  # noqa: E402

NOW = 1_800_000_000.0
DAY = 86400


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for name in ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "XDG_DATA_HOME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    return home


@pytest.fixture
def stores(home):
    return wb.Stores.from_env(os.environ)


def folder(home, name):
    path = home / "work" / name
    path.mkdir(parents=True, exist_ok=True)
    return str(path)


def iso(epoch):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat().replace("+00:00", "Z")


def write_jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


# --- Codex fixture ----------------------------------------------------------

CODEX_COLS = ("id TEXT PRIMARY KEY, rollout_path TEXT, created_at INTEGER, updated_at INTEGER, "
              "source TEXT, cwd TEXT, title TEXT, archived INTEGER DEFAULT 0, git_branch TEXT")


def codex_store(stores, threads):
    """threads: dicts with id, updated, source, cwd, title, events (event_msg types) and optional archived."""
    stores.codex.mkdir(parents=True, exist_ok=True)
    db = stores.codex / "state_5.sqlite"
    conn = sqlite3.connect(db)
    conn.execute(f"create table threads ({CODEX_COLS})")
    for t in threads:
        rollout = stores.codex / "sessions" / f"rollout-{t['id']}.jsonl"
        write_jsonl(rollout, [{"timestamp": iso(t["updated"]), "type": "session_meta", "payload": {"id": t["id"]}}]
                    + [{"timestamp": iso(t["updated"]), "type": "event_msg", "payload": {"type": e}}
                       for e in t.get("events", [])])
        conn.execute("insert into threads values (?,?,?,?,?,?,?,?,?)",
                     (t["id"], str(rollout), int(t["updated"]) - 60, int(t["updated"]), t.get("source", "cli"),
                      t["cwd"], t.get("title", ""), t.get("archived", 0), t.get("branch")))
    conn.commit()
    conn.close()
    return db


def test_codex_threads_state_entry_and_hiding(stores, home):
    cwd = folder(home, "alpha")
    codex_store(stores, [
        {"id": "c-done", "updated": NOW - 3600, "cwd": cwd, "title": "Finished", "source": "vscode",
         "events": ["task_started", "task_complete"], "branch": "main"},
        {"id": "c-live", "updated": NOW - 60, "cwd": cwd, "title": "Working", "events": ["task_started"]},
        {"id": "c-quiet", "updated": NOW - 7200, "cwd": cwd, "title": "Quiet", "events": ["task_complete", "task_started"]},
        {"id": "c-abort", "updated": NOW - 100, "cwd": cwd, "title": "Aborted", "events": ["task_started", "turn_aborted"]},
        {"id": "c-sub", "updated": NOW - 50, "cwd": cwd, "title": "Guardian review",
         "source": '{"subagent":{"other":"guardian"}}', "events": ["task_complete"]},
        {"id": "c-exec", "updated": NOW - 40, "cwd": cwd, "title": "Worker", "source": "exec"},
        {"id": "c-arch", "updated": NOW - 30, "cwd": cwd, "title": "Archived", "archived": 1},
        {"id": "c-empty", "updated": NOW - 20, "cwd": cwd, "title": ""},
        {"id": "c-old", "updated": NOW - 30 * DAY, "cwd": cwd, "title": "Old"},
    ])
    got = {t.id: t for t in wb.collect(stores, tools=["codex"], since=NOW - 7 * DAY, now=NOW)}
    assert set(got) == {"c-done", "c-live", "c-quiet", "c-abort"}
    assert got["c-done"].state == "idle" and got["c-done"].entry == "app" and got["c-done"].branch == "main"
    assert got["c-live"].state == "working"
    assert got["c-quiet"].state == "stalled"
    assert got["c-abort"].state == "interrupted"

    every = {t.id: t for t in wb.collect(stores, tools=["codex"], since=0, hidden=True, archived=True, now=NOW)}
    assert every["c-sub"].entry == "subagent" and every["c-sub"].hidden
    assert every["c-exec"].hidden and every["c-arch"].archived
    assert "c-empty" not in every and "c-old" in every


def test_codex_state_survives_a_record_larger_than_the_tail(stores, home, monkeypatch):
    monkeypatch.setattr(wb, "TAIL_GROWTH", (256, 4096, 1 << 20))
    codex_store(stores, [{"id": "c-big", "updated": NOW - 60, "cwd": folder(home, "a"), "title": "Big",
                          "events": ["task_started", "task_complete"]}])
    rollout = next((stores.codex / "sessions").glob("*.jsonl"))
    with open(rollout, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "world_state", "payload": {"blob": "x" * 20000}}) + "\n")
    [thread] = wb.collect(stores, tools=["codex"], since=0, now=NOW)
    assert thread.state == "idle"


def test_codex_tolerates_an_older_schema(stores, home):
    stores.codex.mkdir(parents=True)
    conn = sqlite3.connect(stores.codex / "state_4.sqlite")
    conn.execute("create table threads (id TEXT, rollout_path TEXT, updated_at INTEGER, source TEXT, cwd TEXT, title TEXT)")
    conn.execute("insert into threads values ('c-1', '', ?, 'cli', ?, 'Old schema')", (int(NOW), folder(home, "b")))
    conn.commit()
    conn.close()
    [thread] = wb.collect(stores, tools=["codex"], since=0, now=NOW)
    assert (thread.title, thread.state, thread.archived, thread.branch) == ("Old schema", "unknown", False, None)


# --- Claude Code fixture ----------------------------------------------------

def claude_rows(sid, cwd, updated, *, title=None, entrypoint="cli", derived=False, tail=()):
    base = {"sessionId": sid, "cwd": cwd, "entrypoint": entrypoint, "gitBranch": "feature/x"}
    rows = []
    if derived:
        rows.append({"type": "derived-from", "sessionId": sid, "sessions": [{"type": "claude_code_session", "id": "p"}]})
    rows.append({**base, "type": "user", "timestamp": iso(updated - 120),
                 "message": {"role": "user", "content": "Please tidy the fixture module"}})
    rows.append({**base, "type": "assistant", "timestamp": iso(updated - 60),
                 "message": {"role": "assistant", "stop_reason": "end_turn", "content": [{"type": "text", "text": "ok"}]}})
    if title:
        rows.append({"type": "ai-title", "aiTitle": "Machine title", "sessionId": sid})
        rows.append({"type": "custom-title", "customTitle": title, "sessionId": sid})
    rows.extend({**base, **r} for r in tail)
    rows.append({**base, "type": "system", "subtype": "away_summary", "timestamp": iso(updated)})
    return rows


def claude_store(stores, project, sid, rows, mtime=None):
    path = stores.claude / "projects" / project / f"{sid}.jsonl"
    write_jsonl(path, rows)
    if mtime:
        os.utime(path, (mtime, mtime))
    return path


def test_claude_threads_title_entry_branch_and_state(stores, home):
    cwd = folder(home, "proj")
    claude_store(stores, "-proj", "s-titled", claude_rows("s-titled", cwd, NOW - 600, title="Named thread"), NOW)
    claude_store(stores, "-proj", "s-prompt", claude_rows("s-prompt", cwd, NOW - 900), NOW)
    claude_store(stores, "-proj", "s-side", claude_rows("s-side", cwd, NOW - 30, entrypoint="claude-desktop",
                                                        derived=True, tail=[{"type": "user", "timestamp": iso(NOW - 30),
                                                                             "message": {"content": "go on"}}]), NOW)
    claude_store(stores, "-proj", "s-int", claude_rows("s-int", cwd, NOW - 50, tail=[
        {"type": "user", "timestamp": iso(NOW - 50), "message": {"content": [{"type": "text", "text": "[Request interrupted by user]"}]}}]), NOW)
    claude_store(stores, "-proj", "s-tool", claude_rows("s-tool", cwd, NOW - 5000, tail=[
        {"type": "assistant", "timestamp": iso(NOW - 5000), "message": {"stop_reason": "tool_use", "content": []}},
        {"type": "user", "timestamp": iso(NOW - 5000), "message": {"content": [{"type": "tool_result", "content": "x"}]}}]), NOW)
    claude_store(stores, "-proj", "s-cmd", [
        {"type": "user", "cwd": cwd, "timestamp": iso(NOW - 70), "message": {
            "content": "<command-name>/recap</command-name>\n<command-message>recap</command-message>"}},
        {"type": "system", "subtype": "turn_duration", "timestamp": iso(NOW - 70)}], NOW)
    claude_store(stores, "-proj", "s-empty", [{"type": "mode", "sessionId": "s-empty"}], NOW)
    claude_store(stores, "-proj", "s-stale", claude_rows("s-stale", cwd, NOW - 40 * DAY), NOW)  # touched, not active
    write_jsonl(stores.claude / "projects" / "-proj" / "s-titled" / "subagents" / "agent-1.jsonl",
                claude_rows("agent-1", cwd, NOW))

    got = {t.id: t for t in wb.collect(stores, tools=["claude"], since=NOW - 7 * DAY, now=NOW)}
    assert set(got) == {"s-titled", "s-prompt", "s-side", "s-int", "s-tool", "s-cmd"}
    assert got["s-titled"].title == "Named thread"
    assert got["s-titled"].folder == cwd and got["s-titled"].branch == "feature/x"
    assert got["s-titled"].state == "idle" and got["s-titled"].entry == "cli"
    assert got["s-titled"].updated == pytest.approx(NOW - 600)
    assert got["s-prompt"].title == "Please tidy the fixture module"
    assert got["s-side"].entry == "desktop-side" and got["s-side"].state == "working"
    assert got["s-int"].state == "interrupted"
    assert got["s-tool"].state == "stalled"
    assert got["s-cmd"].title == "/recap" and got["s-cmd"].state == "idle"


# --- OpenCode fixture -------------------------------------------------------

def opencode_store(stores, sessions, table="session_v2"):
    stores.opencode.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(stores.opencode / "opencode.db")
    extra = ", time_busy INTEGER, time_idle INTEGER, idle_outcome TEXT" if table == "session_v2" else ""
    conn.execute(f"create table {table} (id TEXT PRIMARY KEY, project_id TEXT, parent_id TEXT, directory TEXT, "
                 f"title TEXT, time_updated INTEGER, time_archived INTEGER{extra})")
    for s in sessions:
        values = [s["id"], "p", s.get("parent"), s["dir"], s["title"], int(s["updated"] * 1000), s.get("archived")]
        if table == "session_v2":
            values += [s.get("busy"), s.get("idle"), s.get("outcome")]
        conn.execute(f"insert into {table} values ({','.join('?' * len(values))})", values)
    conn.commit()
    conn.close()


def test_opencode_threads_from_session_v2(stores, home):
    repo = Path(folder(home, "oc"))
    (repo / ".git").mkdir()
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/oc-branch\n")
    ms = lambda t: int(t * 1000)  # noqa: E731
    opencode_store(stores, [
        {"id": "ses_done", "dir": str(repo), "title": "Done", "updated": NOW - 100,
         "busy": ms(NOW - 400), "idle": ms(NOW - 100), "outcome": "succeeded"},
        {"id": "ses_busy", "dir": str(repo), "title": "Busy", "updated": NOW - 10, "busy": ms(NOW - 10), "idle": ms(NOW - 900)},
        {"id": "ses_fail", "dir": str(repo), "title": "Failed", "updated": NOW - 200,
         "busy": ms(NOW - 300), "idle": ms(NOW - 200), "outcome": "failed"},
        {"id": "ses_child", "dir": str(repo), "title": "Child", "updated": NOW - 5, "parent": "ses_busy"},
        {"id": "ses_arch", "dir": str(repo), "title": "Archived", "updated": NOW - 5, "archived": ms(NOW)},
    ])
    got = {t.id: t for t in wb.collect(stores, tools=["opencode"], since=NOW - DAY, now=NOW)}
    assert set(got) == {"ses_done", "ses_busy", "ses_fail"}
    assert (got["ses_done"].state, got["ses_busy"].state, got["ses_fail"].state) == ("idle", "working", "failed")
    assert got["ses_done"].branch == "oc-branch"
    every = {t.id for t in wb.collect(stores, tools=["opencode"], since=0, hidden=True, archived=True, now=NOW)}
    assert {"ses_child", "ses_arch"} <= every


def test_opencode_legacy_session_table(stores, home):
    opencode_store(stores, [{"id": "ses_old", "dir": folder(home, "o"), "title": "Legacy", "updated": NOW}], table="session")
    [thread] = wb.collect(stores, tools=["opencode"], since=0, now=NOW)
    assert (thread.id, thread.state) == ("ses_old", "unknown")


def test_git_branch_follows_a_worktree_gitdir_file(tmp_path):
    gitdir = tmp_path / "main.git" / "worktrees" / "wt"
    gitdir.mkdir(parents=True)
    (gitdir / "HEAD").write_text("ref: refs/heads/wt-branch\n")
    wt = tmp_path / "wt" / "sub"
    wt.mkdir(parents=True)
    (tmp_path / "wt" / ".git").write_text(f"gitdir: {gitdir}\n")
    assert wb.git_branch(str(wt)) == "wt-branch"
    (gitdir / "HEAD").write_text("0123456789abcdef\n")
    assert wb.git_branch(str(wt)) is None


# --- Index ------------------------------------------------------------------

def test_one_broken_store_does_not_hide_the_others(stores, home):
    stores.codex.mkdir(parents=True)
    (stores.codex / "state_5.sqlite").write_bytes(b"this is not a database" * 100)
    opencode_store(stores, [{"id": "ses_ok", "dir": folder(home, "x"), "title": "Fine", "updated": NOW}])
    warnings = []
    threads = wb.collect(stores, since=0, now=NOW, warn=warnings.append)
    assert [t.key for t in threads] == ["opencode:ses_ok"]
    assert len(warnings) == 1 and warnings[0].startswith("codex: store unreadable")


def test_missing_stores_are_silent(stores):
    warnings = []
    assert wb.collect(stores, since=0, now=NOW, warn=warnings.append) == []
    assert warnings == []


def test_stores_are_never_written(stores, home):
    codex_db = codex_store(stores, [{"id": "c-1", "updated": NOW, "cwd": folder(home, "a"), "title": "T"}])
    opencode_store(stores, [{"id": "ses_1", "dir": folder(home, "b"), "title": "T", "updated": NOW}])
    snapshot = lambda: {p: (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)  # noqa: E731
                        for root in (stores.codex, stores.opencode) for p in root.rglob("*") if p.is_file()}
    before = snapshot()
    for root in (stores.codex, stores.opencode):
        os.chmod(root, 0o555)
    try:
        threads = wb.collect(stores, since=0, now=NOW)
    finally:
        for root in (stores.codex, stores.opencode):
            os.chmod(root, 0o755)
    assert {t.key for t in threads} == {"codex:c-1", "opencode:ses_1"}
    assert snapshot() == before and codex_db.exists()


def test_wal_store_in_a_read_only_folder_is_read_as_immutable(stores, home):
    opencode_store(stores, [{"id": "ses_w", "dir": folder(home, "w"), "title": "WAL", "updated": NOW}])
    conn = sqlite3.connect(stores.opencode / "opencode.db")
    conn.execute("pragma journal_mode=wal")
    conn.close()
    (stores.opencode / "opencode.db-wal").write_bytes(b"")  # a WAL, but no -shm and no way to create one
    before = sorted(p.name for p in stores.opencode.iterdir())
    os.chmod(stores.opencode, 0o555)
    warnings = []
    try:
        threads = wb.collect(stores, since=0, now=NOW, warn=warnings.append)
    finally:
        os.chmod(stores.opencode, 0o755)
    assert [t.key for t in threads] == ["opencode:ses_w"]
    assert sorted(p.name for p in stores.opencode.iterdir()) == before
    assert len(warnings) == 1 and "immutable" in warnings[0]


def test_pending_ci_wake_waiter_marks_its_thread(stores, home):
    codex_store(stores, [{"id": "c-ci", "updated": NOW, "cwd": folder(home, "a"), "title": "Pushes"},
                         {"id": "c-other", "updated": NOW, "cwd": folder(home, "a"), "title": "Other"}])
    stores.ci_wake.mkdir(parents=True)
    waiter = {"key": "k1", "target": "forgejo:o/r run 7", "wakes": "codex:c-ci", "started": NOW - 60, "updated": NOW - 30, "runs": []}
    (stores.ci_wake / "k1.json").write_text(json.dumps(waiter))
    (stores.ci_wake / "k2.json").write_text(json.dumps({**waiter, "wakes": "codex:c-other", "outcome": "done"}))
    (stores.ci_wake / "k3.json").write_text(json.dumps({**waiter, "wakes": "stdout"}))
    got = {t.id: t for t in wb.collect(stores, since=0, now=NOW)}
    assert got["c-ci"].ci == "forgejo:o/r run 7" and wb.state_label(got["c-ci"]).endswith("+ci")
    assert got["c-other"].ci is None


# --- Output, open and pick --------------------------------------------------

def test_list_json_and_table_through_main(stores, home, capsys):
    cwd = folder(home, "proj")
    claude_store(stores, "-proj", "s-1", claude_rows("s-1", cwd, NOW - 60, title="Evil\x1b[31m title\nsecond line"))
    assert wb.main(["list", "--json", "--days", "0"]) == 0
    [row] = json.loads(capsys.readouterr().out)
    assert row["key"] == "claude:s-1" and row["folder_exists"] and row["resume"] == ["claude", "--resume", "s-1"]
    assert "\x1b" not in row["title"] and "\n" not in row["title"]
    assert wb.main(["list", "--days", "0"]) == 0
    out = capsys.readouterr().out
    assert "~/work/proj" in out and "claude:s-1" in out and "\x1b" not in out


@pytest.mark.parametrize("tool,make,expected", [
    ("codex", lambda s, cwd: codex_store(s, [{"id": "c-9", "updated": NOW, "cwd": cwd, "title": "x"}]), ["codex", "resume", "c-9"]),
    ("claude", lambda s, cwd: claude_store(s, "-p", "s-9", claude_rows("s-9", cwd, NOW)), ["claude", "--resume", "s-9"]),
    ("opencode", lambda s, cwd: opencode_store(s, [{"id": "ses_9", "dir": cwd, "title": "x", "updated": NOW}]),
     ["opencode", "--session", "ses_9"]),
])
def test_open_launches_kitty_in_the_folder_with_the_resume_command(stores, home, tool, make, expected, monkeypatch):
    cwd = folder(home, "p")
    make(stores, cwd)
    monkeypatch.setattr(wb.shutil, "which",
                        lambda exe, path=None: None if exe == "opencode-unsandboxed" else f"/bin/{exe}")
    spawned = []
    key = f"{tool}:{expected[-1]}"
    assert wb.open_thread(stores, key, spawn=spawned.append) == 0
    assert spawned == [["kitty", "--directory", cwd, *expected]]


def test_open_finds_old_and_hidden_threads_by_id(stores, home, capsys):
    codex_store(stores, [{"id": "c-old", "updated": NOW - 400 * DAY, "cwd": folder(home, "p"), "title": "x",
                          "source": "exec", "archived": 1}])
    assert wb.open_thread(stores, "codex:c-old", dry_run=True) == 0
    assert capsys.readouterr().out.strip().endswith("codex resume c-old")


@pytest.mark.parametrize("key", ["claude", "vim:abc", "claude:../../etc", "claude:a b", ""])
def test_open_rejects_malformed_keys(stores, key, capsys):
    assert wb.open_thread(stores, key) == 2
    assert "expected <tool>:<id>" in capsys.readouterr().err


def test_open_refuses_unknown_thread_and_gone_folder(stores, home, capsys):
    gone = folder(home, "gone")
    codex_store(stores, [{"id": "c-g", "updated": NOW, "cwd": gone, "title": "x"}])
    os.rmdir(gone)
    assert wb.open_thread(stores, "codex:nope") == 2
    assert wb.open_thread(stores, "codex:c-g") == 2
    assert "no longer exists" in capsys.readouterr().err


class FakeMenu:
    def __init__(self, pick_index=0, code=0):
        self.pick_index, self.code, self.lines = pick_index, code, None

    def __call__(self, cmd, input, text, capture_output):
        self.lines = input.split("\n")
        chosen = self.lines[self.pick_index] if self.code == 0 else ""
        return type("P", (), {"returncode": self.code, "stdout": chosen + "\n"})()


def test_pick_opens_the_chosen_line_and_skips_gone_folders(stores, home, capsys):
    live, gone = folder(home, "live"), folder(home, "gone")
    codex_store(stores, [{"id": "c-live", "updated": NOW - 10, "cwd": live, "title": "Live one"},
                         {"id": "c-gone", "updated": NOW, "cwd": gone, "title": "Gone one"}])
    os.rmdir(gone)
    threads = wb.collect(stores, since=0, now=NOW)
    menu = FakeMenu(0)
    assert wb.pick(stores, threads, ["menu"], NOW, str(home), dry_run=True, run=menu) == 0
    assert len(menu.lines) == 1 and "Live one" in menu.lines[0] and menu.lines[0].endswith("codex:c-live")
    assert capsys.readouterr().out.strip() == f"kitty --directory {live} codex resume c-live"


def test_pick_cancelled_exits_1(stores, home):
    codex_store(stores, [{"id": "c-1", "updated": NOW, "cwd": folder(home, "p"), "title": "x"}])
    threads = wb.collect(stores, since=0, now=NOW)
    assert wb.pick(stores, threads, ["menu"], NOW, str(home), run=FakeMenu(code=1)) == 1


def test_topic_answers_help_through_the_front_door():
    import subprocess
    proc = subprocess.run([str(ROOT / "bin" / "agentops"), "workbench", "--help"], capture_output=True, text=True)
    assert proc.returncode == 0 and "agentops workbench" in proc.stdout


# --- Review findings ---------------------------------------------------------

def test_store_text_never_puts_control_or_bidi_characters_on_screen(stores, home, capsys):
    cwd = folder(home, "p")
    rows = claude_rows("s-ok", cwd, NOW - 60, title="safe‮evil x")
    for row in rows:
        if "entrypoint" in row:
            row["entrypoint"] = "cli\x1b]0;pwned\x07"
    claude_store(stores, "-p", "s-ok", rows)
    claude_store(stores, "-p", "abc\x1b[31mX", claude_rows("bad", cwd, NOW - 60))  # id that could never be opened
    codex_store(stores, [{"id": "c-1", "updated": NOW, "cwd": cwd, "title": "t", "source": "weird\x1b[2J"}])
    assert wb.main(["list", "--days", "0", "--hidden"]) == 0
    out = capsys.readouterr().out
    assert not any(ord(c) < 32 and c != "\n" or 0x7f <= ord(c) <= 0x9f or c in "‮ " for c in out)
    assert "claude:s-ok" in out and "abc" not in out


def test_a_cleanly_closed_wal_store_gets_no_side_files(stores, home):
    opencode_store(stores, [{"id": "ses_w", "dir": folder(home, "w"), "title": "WAL", "updated": NOW}])
    conn = sqlite3.connect(stores.opencode / "opencode.db")
    conn.execute("pragma journal_mode=wal")
    conn.close()
    before = sorted(p.name for p in stores.opencode.iterdir())
    assert before == ["opencode.db"]
    warnings = []
    assert [t.key for t in wb.collect(stores, since=0, now=NOW, warn=warnings.append)] == ["opencode:ses_w"]
    assert sorted(p.name for p in stores.opencode.iterdir()) == before and warnings == []


def test_a_live_wal_store_is_read_with_its_wal(stores, home):
    opencode_store(stores, [{"id": "ses_a", "dir": folder(home, "w"), "title": "A", "updated": NOW}])
    writer = sqlite3.connect(stores.opencode / "opencode.db")
    writer.execute("pragma journal_mode=wal")
    writer.execute("pragma wal_autocheckpoint=0")
    writer.execute("insert into session_v2 (id, project_id, directory, title, time_updated) values ('ses_b','p',?,'B',?)",
                   (folder(home, "w"), int(NOW * 1000)))
    writer.commit()  # only in the WAL while the writer stays open
    try:
        keys = {t.key for t in wb.collect(stores, since=0, now=NOW)}
    finally:
        writer.close()
    assert keys == {"opencode:ses_a", "opencode:ses_b"}


def test_claude_turn_ended_by_a_local_command_or_meta_row_is_idle(stores, home):
    cwd = folder(home, "p")
    tail = [
        {"type": "user", "timestamp": iso(NOW - 900), "message": {"content": "<command-name>/model</command-name>"}},
        {"type": "user", "timestamp": iso(NOW - 900), "message": {"content": "<local-command-stdout>Set model</local-command-stdout>"}},
        {"type": "system", "subtype": "local_command", "timestamp": iso(NOW - 900)},
        {"type": "user", "isMeta": True, "timestamp": iso(NOW - 900), "message": {"content": "<system-reminder>x</system-reminder>"}},
    ]
    claude_store(stores, "-p", "s-local", claude_rows("s-local", cwd, NOW - 900, tail=tail))
    [thread] = wb.collect(stores, tools=["claude"], since=0, now=NOW)
    assert thread.state == "idle"


def test_a_malformed_ci_wake_file_does_not_break_the_listing(stores, home):
    codex_store(stores, [{"id": "c-1", "updated": NOW, "cwd": folder(home, "a"), "title": "x"}])
    stores.ci_wake.mkdir(parents=True)
    (stores.ci_wake / "a.json").write_text("[1, 2]")
    (stores.ci_wake / "b.json").write_text(json.dumps({"wakes": "codex:c-1", "updated": "soon"}))
    assert [t.ci for t in wb.collect(stores, since=0, now=NOW)] == [None]


def test_pick_matches_a_real_menu_line_with_a_short_age(stores, home, capsys):
    cwd = folder(home, "p")
    codex_store(stores, [{"id": "c-1", "updated": NOW - 300, "cwd": cwd, "title": "One"},
                         {"id": "c-11", "updated": NOW - 200, "cwd": cwd, "title": "Eleven"}])
    threads = wb.collect(stores, since=0, now=NOW)

    def menu(cmd, input, text, capture_output):  # rofi prints the chosen line as shown
        line = next(l for l in input.split("\n") if l.endswith("codex:c-1"))
        return type("P", (), {"returncode": 0, "stdout": line + "\n"})()

    assert wb.pick(stores, threads, ["rofi"], NOW, str(home), dry_run=True, run=menu) == 0
    assert capsys.readouterr().out.strip().endswith("codex resume c-1")
