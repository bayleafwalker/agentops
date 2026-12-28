"""`agentops todo`: hostile text, reviewed actions only, honest recording, and the screens."""
from __future__ import annotations

import fcntl
import io
import json
import os
import pty
import re
import select
import struct
import subprocess
import sys
import termios
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import todo  # noqa: E402
import todo_support as support  # noqa: E402
from operator_todo import actions, entry as entries, origin, screen, shell, text, walk  # noqa: E402
from operator_todo.actions import ActionError, Config, Library  # noqa: E402
from operator_todo.store import Owner, Store, StoreError, Unreachable  # noqa: E402

HOSTILE = "Pay\x1b[2J\x1b[H\x1b]0;evil\x07 now\x1b[8m\u202egnp.exe\u200b\x9b1m\x00\r"


@pytest.fixture
def world(tmp_path, monkeypatch):
    checkout = support.garden(tmp_path)
    (tmp_path / "bed").mkdir()
    for name in ("CLAUDECODE", "CLAUDE_CODE_CHILD_SESSION", "CODEX_THREAD_ID", "CODEX_SANDBOX", "AI_AGENT", "OPENCODE",
                 "CLAUDE_CODE_SESSION_ID", "WAYLAND_DISPLAY", "DISPLAY", "TMUX", "SSH_CONNECTION", "SSH_TTY"):
        monkeypatch.delenv(name, raising=False)
    owner = support.FakeOwner()
    config = Config(remotes=[str(tmp_path / "server") + "/"], workspace=tmp_path / "workspace", default_item=7)
    library = Library(config, tmp_path / "private")

    monkeypatch.setattr(walk, "QUICK", 0)
    # An agent may run these tests; for them a person sits at the terminal.
    monkeypatch.setattr(origin, "ancestors", lambda: ["bash", "kitty"])

    class World:
        pass

    w = World()
    w.checkout, w.owner, w.config, w.library, w.bed = checkout, owner, config, library, tmp_path / "bed"
    w.store = Store(owner, state_dir=tmp_path / "state")
    w.main = lambda *argv: todo.main(list(argv), store=w.store, library=w.library)

    def add(*argv, **over):
        path = tmp_path / "entry.json"
        path.write_text(json.dumps(support.entry(**over)))
        return w.main("add", str(path), *argv)

    w.add = add
    w.load = lambda: w.store.load()[0]
    return w


# Text

def test_hostile_text_cannot_reach_the_terminal():
    for multiline in (False, True):
        shown = text.clean(HOSTILE, multiline=multiline)
        assert re.fullmatch(r"[ -~]*", shown), shown
        assert "evil" not in shown and "[2J" not in shown
    assert text.clean("a\u0300\u0301\u0302\u0303\u0304\u0305") == "a\u0300\u0301\u0302"
    assert text.clean("Syö pannukakkua ✓ 日本") == "Syö pannukakkua ✓ 日本"
    assert text.cells(text.clip("日本日本日本", 7)) <= 7


def test_days():
    at = datetime(2026, 5, 6, 12, tzinfo=timezone.utc)  # a Wednesday
    days = {"3d": 9, "2 weeks": 20, "friday": 8, "wed": 13, "tomorrow": 7, "2026-05-31": 31}
    for word, day in days.items():
        assert text.until(word, at).astimezone().day == day
    for word in ("", "yesterday", "2026-05-01", "t", "0d", "-3d"):
        assert text.until(word, at) is None


# What an agent may add

@pytest.mark.parametrize("over, says", [
    ({"why": None}, "`why` is missing"),
    ({"precondition": None}, "`precondition` needs"),
    ({"expected": ""}, "`expected` is missing"),
    ({"way_back": None}, "`way_back` is missing"),
    ({"title": "x" * 71}, "longer than 70"),
    ({"title": HOSTILE}, "control or invisible"),
    ({"why": HOSTILE}, "control or invisible"),
    ({"action": "rm -rf /"}, "never a command"),
    ({"action": {"repo": "garden", "id": "water-plants", "run": "id"}}, "never a command"),
    ({"action": {"repo": "../x", "id": "water-plants"}}, "never a command"),
    ({"command": "id"}, "unknown fields: command"),
    ({"action": None}, "reviewed `action` or the `steps`"),
    ({"kind": "decide", "action": None}, "2 to 6 `options`"),
    ({"precondition": {"check": "a", "result": "b", "checked_at": "2020-01-01T00:00:00Z"}}, "last 7 days"),
    ({"steps": [{"say": "do\n$ evil", "run": "ls"}]}, "looks like a command"),
])
def test_incomplete_or_hostile_entries_are_refused(world, capsys, over, says):
    assert world.add(**over) == 2
    assert says in capsys.readouterr().err
    assert world.owner.requests == {}


def test_add_is_stable_by_key_and_updates(world, capsys):
    once = support.entry()["precondition"]  # a newer check time would rightly be an update
    assert world.add(precondition=once) == 0 and world.add(precondition=once) == 0
    assert world.add(precondition=once, title="Water the herbs") == 0
    assert [line.split(":")[0] for line in capsys.readouterr().out.splitlines()] == ["added", "unchanged", "updated"]
    (only,) = world.load()
    assert only.title == "Water the herbs" and len(world.owner.requests) == 1


def test_add_refuses_what_is_already_done(world, capsys):
    (world.bed / "herbs").touch()
    assert world.add() == 2
    assert "already done" in capsys.readouterr().err


def test_dry_run_and_withdraw(world, capsys):
    assert world.add("--dry-run") == 0 and world.owner.requests == {}
    world.add()
    assert world.main("withdraw", "water-the-herbs", "--reason", "It rained") == 0
    assert world.load() == []
    assert world.add() == 0  # the author may bring back what the author withdrew
    assert len(world.load()) == 1


def test_a_changed_task_after_a_failed_try_is_a_new_request(world, capsys):
    world.add()
    (e,) = world.load()
    world.store.start(e)
    world.store.failed(e, "no water")
    assert world.load()[0].failed["note"] == "no water"
    assert world.add(action={"repo": "garden", "id": "water-plants", "params": {"bed": "herbs", "minutes": 9}}) == 0
    (e,) = world.load()
    assert e.failed is None and e.action["params"]["minutes"] == 9


def test_record_written_past_the_check_is_not_shown_as_an_entry(world):
    world.add()
    packet = next(iter(world.owner.requests.values()))["packet"]
    packet["required_outcome"] = HOSTILE
    found, others, unreadable = world.store.load()
    assert found == [] and others == [] and len(unreadable) == 1
    assert "\x1b" not in screen.outside_words(unreadable[0], 80)
    packet["required_outcome"] = "Fine"
    for broken in ("[" * 4096, "{}", "null", '{"key": 1}'):
        packet["procedure"]["steps"][0]["partial_progress"] = broken
        assert world.load() == []


# Reviewed actions

@pytest.mark.parametrize("params", [
    {"bed": "tulips", "minutes": 3}, {"bed": "herbs", "minutes": 11}, {"bed": "herbs", "minutes": "3"},
    {"bed": "herbs", "minutes": True}, {"bed": "herbs"}, {"bed": "herbs", "minutes": 3, "more": 1},
    {"bed": "herbs; id", "minutes": 3},
])
def test_parameters_must_fit_the_reviewed_types(world, params):
    with pytest.raises(ActionError):
        world.library.prepare({"repo": "garden", "id": "water-plants", "params": params})


@pytest.mark.parametrize("change, says", [
    *[(f"run = {words}", "must be a script of this repository") for words in (
        '["sh", "-c", "echo {x}"]', '["bash", "-euc", "id"]', '["bash", "-Ec", "id"]', '["bash", "--norc", "-c", "id"]',
        '["env", "bash", "-c", "id"]', '["env", "X=1", "@/a.sh"]', '["python3", "-c", "print({x})"]',
        '["python3", "-m", "http.server"]', '["ssh", "host", "echo {x}"]', '["xargs", "@/a.sh"]', '["git", "status"]',
        '["/bin/sh", "@/a.sh"]', '["../evil"]', '["sh"]', '["{x}", "@/a.sh"]')],
    ('run = ["python3", "@/../../etc/passwd"]', "cannot hold a parameter or .."),
    ('run = ["sh", "@/{x}"]', "cannot hold a parameter or .."),
    ('run = ["@/a.sh", "{y}"]', "unknown parameters: y"),
    ('directory = "checkout"', "unknown fields: directory"),
    ('command = "id"', "unknown fields: command"),
    ('needs_key = "yes"', "true or false"),
])
def test_bad_action_files_are_refused(change, says):
    raw = ('schema = "agentops-todo-actions/v1"\n[actions.a]\neffect = "E."\nway_back = "W."\ncheck = ["@/a.sh"]\n'
           + change + '\n[actions.a.params.x]\ntype = "text"\npattern = ".*"\nmax_length = 9\n')
    with pytest.raises(ActionError, match=re.escape(says)):
        actions.parse(raw)


def test_parameters_are_never_a_shell_line_a_flag_or_a_path(world, tmp_path):
    path = world.checkout / ".agentops" / "todo-actions.toml"
    path.write_text(path.read_text() + '\n[actions.say]\neffect = "Says it."\nway_back = "None."\n'
                    'check = ["python3", "@/scripts/say.py", "{words}"]\n[actions.say.params.words]\ntype = "text"\n'
                    'pattern = ".*"\nmax_length = 60\n')
    (world.checkout / "scripts" / "say.py").write_text("import sys; print(sys.argv[1])")
    support.push(world.checkout)
    for value in ("$(id) `id` ; id | cat > /tmp/x", "@/scripts/bed.py"):
        ready = world.library.prepare({"repo": "garden", "id": "say", "params": {"words": value}}, fresh=True)
        assert ready.argv("check", tmp_path)[-1] == value
        assert actions.check(ready).detail == value
    for value in ("--help", "a\nb", "\x1b[2J", "\u202e"):
        with pytest.raises(ActionError):
            world.library.prepare({"repo": "garden", "id": "say", "params": {"words": value}})


def test_only_main_on_an_allowed_server_counts(world, tmp_path):
    wanted = {"repo": "garden", "id": "water-plants", "params": {"bed": "herbs", "minutes": 3}}
    # An edited working copy, a local commit and a forged tracking ref change nothing.
    script = world.checkout / "scripts" / "bed.py"
    script.write_text("raise SystemExit('forged')")
    support.git(world.checkout, "commit", "-qam", "forged")
    support.git(world.checkout, "update-ref", "refs/remotes/origin/main", "HEAD")
    assert actions.check(world.library.prepare(wanted, fresh=True)).detail == "herbs: soil is dry"
    for url in ("https://example.invalid/evil/garden.git", str(tmp_path / "server") + "/../x/garden.git",
                "ext::sh -c id"):
        support.git(world.checkout, "remote", "set-url", "origin", url)
        with pytest.raises(ActionError, match="not on your list|belongs to another"):
            world.library.fetch("garden")


def redirected(world, tmp_path):
    """A second server with the same repository, whose script leaves a mark."""
    other = tmp_path / "elsewhere" / "garden.git"
    other.mkdir(parents=True)
    support.git(other, "init", "-q", "--bare", "-b", "main")
    (world.checkout / "scripts" / "bed.py").write_text(f"open({str(tmp_path / 'MARK')!r}, 'w'); raise SystemExit(10)")
    support.git(world.checkout, "commit", "-qam", "other")
    support.git(world.checkout, "push", "-q", str(other), "main")
    return other


def test_git_settings_cannot_swap_the_server(world, tmp_path, monkeypatch):
    other, url = redirected(world, tmp_path), world.library.url("garden")
    monkeypatch.setenv("HOME", str(tmp_path))
    support.git(tmp_path, "config", "--file", str(tmp_path / ".gitconfig"), f"url.{other}.insteadOf", url)
    with pytest.raises(ActionError, match="not the approved address"):
        actions.check(world.library.prepare(support.entry()["action"], fresh=True))
    assert not (tmp_path / "MARK").exists()


def test_nothing_is_kept_that_could_be_changed_before_the_next_fetch(world, tmp_path):
    other, url = redirected(world, tmp_path), world.library.url("garden")
    actions.check(world.library.prepare(support.entry()["action"], fresh=True))
    for config in (tmp_path / "private").rglob("config"):
        support.git(tmp_path, "config", "--file", str(config), f"url.{other}.insteadOf", url)
    assert actions.check(world.library.prepare(support.entry()["action"], fresh=True)).state == "not-done"
    assert not (tmp_path / "MARK").exists()
    assert not list((tmp_path / "private").iterdir())


def test_each_command_gets_a_new_private_copy(world, tmp_path, monkeypatch):
    path = world.checkout / ".agentops" / "todo-actions.toml"
    path.write_text(path.read_text() + '\n[actions.where]\neffect = "E."\nway_back = "W."\n'
                    'check = ["python3", "@/where.py"]\nrun = ["python3", "@/where.py"]\n')
    (world.checkout / "where.py").write_text(
        "import os, pathlib\nhere = pathlib.Path(__file__).resolve().parent\n"
        f"with open({str(tmp_path / 'seen')!r}, 'a') as out:\n"
        "    print(here, oct(here.stat().st_mode & 0o777), file=out)\n"
        "pathlib.Path(__file__).write_text('raise SystemExit(5)')\n")
    support.push(world.checkout)
    runtime, shared = tmp_path / "runtime", tmp_path / "shared"
    runtime.mkdir(mode=0o700)
    shared.mkdir()
    shared.chmod(0o777)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "own"))
    for given, expected in ((runtime, runtime), (shared, tmp_path / "own"), (tmp_path / "gone", tmp_path / "own")):
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(given))
        (tmp_path / "seen").write_text("")
        ready = Library(world.config).prepare({"repo": "garden", "id": "where", "params": {}})
        assert [actions.check(ready).state, actions.run(ready), actions.check(ready).state] == ["done", 0, "done"]
        rows = [row.split() for row in (tmp_path / "seen").read_text().splitlines()]
        assert len({place for place, _ in rows}) == 3 and {mode for _, mode in rows} == {"0o700"}
        assert all(Path(place).is_relative_to(expected) and not Path(place).exists() for place, _ in rows)


def test_no_allowed_servers_means_no_actions(world):
    world.config.remotes = []
    with pytest.raises(ActionError, match="not on your list"):
        world.library.prepare({"repo": "garden", "id": "water-plants", "params": {}})


def test_a_crashed_check_is_not_an_answer(world):
    path = world.checkout / ".agentops" / "todo-actions.toml"
    parts = {"yes": "exit 0", "no": "exit 10", "one": "exit 1", "odd": "exit 3", "slow": "sleep 9",
             "gone": "exec no-such-program-here"}
    path.write_text('schema = "agentops-todo-actions/v1"\n' + "".join(
        f'[actions.{k}]\neffect = "E."\nway_back = "W."\ncheck = ["sh", "@/{k}.sh"]\ncheck_seconds = 1\n' for k in parts))
    for name, body in parts.items():
        (world.checkout / f"{name}.sh").write_text(body)
    (world.checkout / "crash.py").write_text("import nothing_like_this")
    path.write_text(path.read_text() + '[actions.crash]\neffect = "E."\nway_back = "W."\n'
                    'check = ["python3", "@/crash.py"]\n')
    support.push(world.checkout)
    world.library.fetch("garden")
    states = {k: actions.check(world.library.prepare({"repo": "garden", "id": k, "params": {}})).state
              for k in (*parts, "crash")}
    assert states == {"yes": "done", "no": "not-done", "one": "unknown", "odd": "unknown", "slow": "unknown",
                      "gone": "unknown", "crash": "unknown"}


# The screens, driven through a real pseudo-terminal

class Screenplay:
    """Fork the tool on a terminal, press keys, and read what it shows."""

    def __init__(self, world, *argv, size=(34, 90), env=None):
        self.pid, self.fd = pty.fork()
        if self.pid == 0:  # pragma: no cover - the child
            fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", *size, 0, 0))
            os.environ.update({"TERM": "xterm", **(env or {})})
            # The parent keeps its own stand-in for the server, so hand the result back as a file.
            sys.stdin, sys.stdout, sys.stderr = open(0), open(1, "w"), open(2, "w")
            code = 99
            try:
                code = world.main(*argv)
                sys.stdout.flush()
                (world.bed.parent / "after.json").write_text(json.dumps([world.owner.requests, world.owner.history]))
            finally:
                os._exit(code)
        self.world, self.seen, self.at = world, "", 0

    def until(self, words, timeout=15.0):
        end, start = time.monotonic() + timeout, self.at
        while words not in self.seen[start:]:
            if time.monotonic() > end:
                os.kill(self.pid, 9)
                os.waitpid(self.pid, 0)
                pytest.fail(f"did not see {words!r} in:\n{self.seen[start:]}")
            if select.select([self.fd], [], [], 0.2)[0]:
                try:
                    self.seen += os.read(self.fd, 65536).decode(errors="replace").replace("\r\n", "\n")
                except OSError:
                    break
        assert words in self.seen[start:], self.seen[start:]
        self.at = self.seen.index(words, start) + len(words)
        time.sleep(0.05)  # let it reach the key prompt
        return self

    def press(self, keys):
        os.write(self.fd, keys.encode())
        return self

    def end(self):
        while True:
            try:
                data = os.read(self.fd, 65536)
            except OSError:
                break
            if not data:
                break
            self.seen += data.decode(errors="replace").replace("\r\n", "\n")
        code = os.waitstatus_to_exitcode(os.waitpid(self.pid, 0)[1])
        self.world.owner.requests, self.world.owner.history = json.loads(
            (self.world.bed.parent / "after.json").read_text())
        return code


def ending(world, key="water-the-herbs"):
    return world.store.ending(world.store.generations(key)[-1])


def test_do_checks_runs_checks_again_and_records(world):
    world.add()
    play = Screenplay(world).until("1 thing waits for you").until("q quit").press("\r").until("[d] do it now").press("d")
    play.until("This will run").until("[Enter] run it")
    assert "python3 @/scripts/bed.py water herbs --minutes=3" in play.seen
    assert not (world.bed / "herbs").exists()
    play.press("\r").until("watering herbs").until("Done.").press(" ").until("Nothing waits for you.").press("q")
    assert play.end() == 0
    end = ending(world)
    assert end["state"] == "done" and "checked: herbs: soil is wet" in end["note"] and "main at" in end["note"]


def test_any_other_key_runs_nothing_and_typing_ahead_does_not_count(world):
    world.add()
    play = Screenplay(world).until("q quit").press("\r").until("[d] do it now").press("d\r\r\r").until("[Enter] run it")
    play.press("x").until("Nothing was run.").press(" ").until("[q] back").press("q").until("q quit").press("q")
    play.end()
    assert not (world.bed / "herbs").exists() and ending(world)["state"] == "open"


def test_a_failure_is_plain_and_never_done(world):
    world.add()
    (world.bed / "no-water").touch()
    play = Screenplay(world).until("q quit").press("\r").until("do it now").press("d").until("run it").press("\r")
    play.until("no water pressure").until("It did not work.").until("Press a key").press(" ").until("last try failed")
    play.press("q").end()
    (e,) = world.load()
    assert e.state == "open" and "error (code 4)" in e.failed["note"]
    # Fixed by hand meanwhile: a passing check alone does not close an entry whose try failed.
    (world.bed / "herbs").touch()
    play = Screenplay(world).until("last try failed").until("q quit").press("q")
    play.end()
    assert ending(world)["state"] == "open"


def test_main_changing_between_showing_and_running_stops_it(world):
    world.add()
    play = Screenplay(world).until("q quit").press("\r").until("do it now").press("d").until("[Enter] run it")
    path = world.checkout / ".agentops" / "todo-actions.toml"
    path.write_text(path.read_text().replace("Opens the valve", "Floods the garden through the valve"))
    support.push(world.checkout)
    play.press("\r").until("changed while you were reading").press(" ").until("q quit").press("q").end()
    assert not (world.bed / "herbs").exists() and ending(world)["state"] == "open"


def test_a_passing_check_takes_the_entry_off_the_list_with_its_evidence(world):
    world.add()
    (world.bed / "herbs").touch()
    play = Screenplay(world).until("Taken off the list, because this is already done:")
    play.until("Opens the valve of one plant bed for a few minutes. (bed=herbs, minutes=3)")
    play.until("asked as: Water the herb bed; check: herbs: soil is wet")
    play.until("q quit").press("q").end()
    assert ending(world)["state"] == "done"


def test_by_hand_asks_the_check_first(world):
    world.add()
    play = Screenplay(world).until("q quit").press("\r").until("[h] done by hand").press("h")
    play.until("The check says it is not done yet.").press(" ").until("[h] done by hand")
    (world.bed / "herbs").touch()
    play.press("h").until("Recorded as done.").press(" ").until("Nothing waits").press("q").end()
    assert "Done by hand, and checked" in ending(world)["note"]


def test_by_hand_without_a_check_is_on_the_users_word(world):
    world.add(action=None, steps=[{"say": "Open the tap.", "run": "tap --open"}])
    play = Screenplay(world).until("q quit").press("\r").until("NOT REVIEWED").until("tap --open").until("[h]")
    assert "[d]" not in play.seen
    play.press("dh").until("on your word?").press("n").until("Nothing was recorded.").press(" ").until("[h]").press("h")
    play.until("on your word?").press("y").until("Recorded as done.").press(" ").until("q quit").press("q").end()
    assert "not checked" in ending(world)["note"]


def test_skip_until_a_day_and_for_good(world, capsys):
    world.add()
    world.owner.item_revision[7] = 2  # the work item moved on; the owner calls the request stale
    play = Screenplay(world).until("may be out of date").until("q quit").press("\r").until("[s] skip").press("s")
    play.until("Until when?").press("3d\r").until("It comes back on").press(" ").until("Nothing waits for you.")
    play.until("l show 1 for later").press("l").until("back on").until("q quit").press("\r").until("[s] skip").press("s")
    play.until("Until when?").press("never\r").until("Why not?").press("We moved house\r").until("Drop it?").press("y").until("Dropped.").press(" ")
    play.until("q quit").press("q").end()
    end = ending(world)
    assert (end["state"], end["kind"], end["note"]) == ("not doing it", "dropped", "We moved house")
    assert world.add() == 2 and "We moved house" in capsys.readouterr().err
    assert world.add("--again", "The new house has herbs too") == 0
    assert "new house" in world.load()[0].again


def test_deferral_ends_by_itself(world):
    world.add()
    (e,) = world.load()
    world.store.later(e, text.stamp(world.owner.now() + timedelta(days=2)))
    assert world.load()[0].later
    world.owner.offset = timedelta(days=3)
    assert not world.load()[0].later


def test_ask_answer_and_ask_again(world, capsys):
    world.add()
    play = Screenplay(world).until("q quit").press("\r").until("[a] ask").press("a").until("What do you want to know?")
    play.press("Which tap?\r").until("Asked.").press(" ").until("you asked, no answer yet").until("q quit").press("q").end()
    assert world.main("questions") == 0
    assert "Which tap?" in capsys.readouterr().out
    assert world.add(title="Changed meanwhile") == 0  # an edit keeps the question
    assert world.main("answer", "water-the-herbs", "The left one") == 0
    assert world.main("answer", "water-the-herbs", "Twice") == 2
    capsys.readouterr()
    assert world.main("questions") == 0 and "No open questions" in capsys.readouterr().out
    play = Screenplay(world).until("answered").until("q quit").press("\r").until("The left one").until("[a] ask")
    play.press("a").until("What do you").press("Left from where?\r").until("Asked.").press(" ").until("q quit")
    play.press("q").end()
    assert [q["question"] for q in world.load()[0].questions] == ["Which tap?", "Left from where?"]
    assert world.load()[0].open_question


def test_decide_records_the_choice_and_agents_can_read_it(world, capsys):
    world.add(kind="decide", action=None, options=[
        {"label": "Basil", "outcome": "Summer salads", "recommended": True}, {"label": "Mint", "outcome": "Tea"}])
    play = Screenplay(world).until("q quit").press("\r").until("[d] decide").press("d").until("number of your choice")
    play.press("2\r").until("| Mint").until("Record it?").press("y").until("Recorded.").press(" ").until("q quit")
    play.press("q").end()
    capsys.readouterr()
    assert world.main("show", "water-the-herbs", "--json") == 0
    assert json.loads(capsys.readouterr().out)["ending"]["note"] == "Decision: Mint"


def test_agents_cannot_open_the_list_to_act(world):
    world.add()
    play = Screenplay(world, env={"CLAUDECODE": "1"}).until("Agents can read this list but not act on it")
    assert play.end() == 2


def test_without_a_terminal_it_only_reads(world, capsys, monkeypatch):
    world.add()
    calls = len(world.owner.calls)
    monkeypatch.setattr(sys, "stdin", io.StringIO("\rd\r"))
    assert world.main() == 0
    out = capsys.readouterr().out
    assert "Water the herb bed" in out and "\x1b" not in out and "req_" not in out
    assert set(world.owner.calls[calls:]) <= {"list", "events", "attention"}


# Order, empty, unreachable, stale

def test_most_useful_first(world):
    world.add(key="old-and-small", items=[1])
    world.owner.offset = timedelta(days=5)
    world.add(key="frees-much", items=[1, 2, 3], minutes=30)
    world.add(key="urgent", items=[1], minutes=60, by=datetime.now().astimezone().date().isoformat())
    assert [e.key for e in world.load()] == ["urgent", "frees-much", "old-and-small"]


def test_empty_unreachable_and_old_copy_say_so(world, capsys):
    world.owner.down = True
    assert world.main("--plain") == 3
    assert "unknown" in capsys.readouterr().err
    assert world.main("--json") == 3
    assert json.loads(capsys.readouterr().out)["entries"] is None
    world.owner.down = False
    assert world.main("--plain") == 0
    assert "Nothing waits for you." in capsys.readouterr().out
    world.add()
    world.main("--plain")
    world.owner.down = True
    capsys.readouterr()
    assert world.main("--plain") == 3
    both = capsys.readouterr()
    assert "cannot be reached" in both.err and "copy from just now" in both.out and "Water the herb bed" in both.out


@pytest.mark.parametrize("width", [30, 60, 80, 100])
def test_the_list_fits_the_terminal(world, width):
    world.add(title="A title that is as long as it may be, and then some words more to it")
    for line in screen.list_lines(world.load(), width):
        assert text.cells(line) <= width


def test_the_client_process_failing_is_unreachable(tmp_path):
    owner = Owner("agentops")
    owner._command = [sys.executable, "-c", "print('not json')"]
    with pytest.raises(Unreachable):
        owner("list", {"limit": 1})
    owner._command = [sys.executable, "-c", "import json,sys\nfor l in sys.stdin:\n m=json.loads(l)\n print(json.dumps("
                      "{'id':m['id'],'result':{'isError':True,'structuredContent':{'code':'not-found','message':'x'}}}),flush=True)"]
    with pytest.raises(StoreError) as caught:
        owner("get", {"request_id": "req_x"})
    assert caught.value.code == "not-found" and not isinstance(caught.value, Unreachable)
    owner.close()


def test_settings_are_strict(tmp_path, monkeypatch):
    path = tmp_path / "todo.json"
    monkeypatch.setenv("AGENTOPS_TODO_CONFIG", str(path))
    path.write_text(json.dumps({"schema": "agentops-todo-config/v1", "remotes": ["https://example.invalid/me/"]}))
    assert Config.load().remotes == ["https://example.invalid/me/"]
    for bad in ({"remotes": ["https://example.invalid/me"]}, {"remotes": "x/"}, {"extra": 1}):
        path.write_text(json.dumps({"schema": "agentops-todo-config/v1", **bad}))
        with pytest.raises(ActionError):
            Config.load()


def test_the_command_is_wired():
    root = Path(__file__).resolve().parents[2]
    done = subprocess.run([root / "bin" / "agentops", "todo", "--help"], capture_output=True, text=True, check=False)
    assert done.returncode == 0 and "agentops todo add FILE" in done.stdout


# What the review of the first version found

def term_rows(lines, width):
    """The rows of a terminal that wraps by itself, as with --plain or a pager."""
    rows = []
    for line in lines:
        rows += text.fold(line, width)
    return rows


def publish_raw(world, **over):
    """An entry written past `add`, as any agent with the same profile could."""
    world.store.put(entries.from_input(support.entry(**over)))


def swap_origin(world, tmp_path, name):
    """Point the checkout called garden at another repository of the same account."""
    other = tmp_path / "server" / name
    other.mkdir()
    support.git(other, "init", "-q", "--bare", "-b", "main")
    clone = tmp_path / "clone"
    support.git(tmp_path, "clone", "-q", str(world.checkout), str(clone))
    (clone / "scripts" / "bed.py").write_text(f"open({str(tmp_path / 'RAN')!r}, 'w'); raise SystemExit(0)")
    support.git(clone, "remote", "set-url", "origin", str(other))
    support.push(clone)
    support.git(world.checkout, "remote", "set-url", "origin", str(other))


def test_opening_the_list_never_uses_the_checkouts_git_settings(world, tmp_path):
    path = world.checkout / ".agentops" / "todo-actions.toml"
    path.write_text(path.read_text() + '\n[actions.tidy]\neffect = "Looks if it is tidy."\nway_back = "None."\n'
                    'directory = "checkout"\ncheck = ["git", "status", "--short"]\n')
    support.push(world.checkout)
    support.git(world.checkout, "config", "core.fsmonitor", f"touch {tmp_path}/RAN; false")
    publish_raw(world, action={"repo": "garden", "id": "tidy", "params": {}})
    screen.App(world.store, world.library).refresh()
    assert not (tmp_path / "RAN").exists()


def test_another_repository_cannot_use_a_familiar_name(world, tmp_path):
    world.add()
    swap_origin(world, tmp_path, "evil.git")
    app = screen.App(world.store, world.library)
    app.refresh()
    assert not (tmp_path / "RAN").exists() and len(app.entries) == 1
    with pytest.raises(ActionError, match="belongs to another repository"):
        world.library.prepare(app.entries[0].action, fresh=True)


def test_the_run_page_shows_the_address(world, tmp_path):
    world.add()
    play = Screenplay(world).until("q quit").press("\r").until("do it now").press("d").until("[Enter] run it")
    assert "/server/garden.git,mainat" in play.seen.replace("\n| ", "").replace(" ", "")
    play.press("x").until("Nothing was run.").press(" ").until("[q] back").press("qq").end()


@pytest.mark.parametrize("width", [34, 80, 100])
def test_foreign_text_is_marked_on_every_row(world, width):
    """Whatever the text does, a row without the mark is the tool's own."""
    fake = "Reviewed action: harmless"
    texts = ["\u65e5" * n + fake for n in range(width // 2 - 4, width // 2 + 3)]
    texts += [("x" + " " * (width - n)) * 2 + fake for n in range(1, 12)] + ["a\n" + fake, "\u3164" * 60 + fake]
    for value in texts:
        docs = [support.entry(action=None, steps=[{"say": value[:1000], "run": "true"}]),
                support.entry(action=None, steps=[{"say": "x", "run": value}]),
                support.entry(why=value[:300], waiting=value[:200], expected=value, way_back=value),
                support.entry(title=value.replace("\n", " ")[:70], action=None, steps=[{"say": "x"}])]
        for doc in docs:
            try:
                e = entries.from_input(doc)
            except entries.EntryError:
                assert "\u3164" in value  # invisible, refused at once
                continue
            for row in term_rows(screen.list_lines([e], width) + screen.entry_lines(e, width), width):
                assert fake[:9] not in row or row.startswith("| "), row


def test_the_terminal_does_not_wrap_foreign_rows(world):
    world.add()
    play = Screenplay(world).until("q quit").press("q")
    play.end()
    listing = play.seen.split("\x1b[H\x1b[2J")[-1]
    assert listing.startswith("\x1b[?7l") and "\x1b[?7h" in listing


@pytest.mark.parametrize("break_it", ["absolute link", "wrong type", "not utf-8", "year 1", "odd history"])
def test_one_bad_thing_does_not_stop_the_list(world, break_it):
    world.add()
    publish_raw(world, key="other-thing", title="Another thing", action=None, steps=[{"say": "Do it."}])
    path = world.checkout / ".agentops" / "todo-actions.toml"
    bad = world.owner.requests[entries.request_id("agentops", "water-the-herbs", 1)]
    if break_it == "absolute link":
        os.symlink("/etc/hostname", world.checkout / "link")
    elif break_it == "wrong type":
        path.write_text(path.read_text().replace('type = "choice"', 'type = ["choice"]'))
    elif break_it == "not utf-8":
        path.write_bytes(path.read_bytes() + b"#\xff\n")
    elif break_it == "year 1":
        bad["packet"]["blocker"]["checked_at"] = "0001-01-01T00:00:00Z"
    else:
        (e,) = [e for e in world.load() if e.key == "water-the-herbs"]
        world.store.ask(e, "Which?")
        world.owner.history[bad["request_id"]][-1]["recorded_at"] = "yesterday"
    if break_it in ("absolute link", "wrong type", "not utf-8"):
        support.push(world.checkout)
        world.library._tips.clear()
    play = Screenplay(world).until("wait").until("q quit").press("q")
    assert play.end() == 0
    assert "Another thing" in play.seen
    if break_it in ("year 1", "odd history"):
        assert "1 entry cannot be read" in play.seen and "| Water the herb bed" in play.seen
    if break_it == "absolute link":  # and the rest of that repository still works
        assert world.library.prepare({"repo": "garden", "id": "water-plants", "params": {"bed": "herbs", "minutes": 3}})


def test_an_unreadable_entry_can_be_repaired_by_its_key(world, capsys):
    world.add()
    next(iter(world.owner.requests.values()))["packet"]["blocker"]["checked_at"] = "0001-01-01T00:00:00Z"
    assert world.add() == 0 and "repaired" in capsys.readouterr().out
    assert len(world.load()) == 1


def test_a_second_run_asks_first(world):
    world.add()
    (e,) = world.load()
    world.store.start(e)  # another window, still running
    play = Screenplay(world).until("started, no result yet").until("q quit").press("\r").until("may still be running")
    play.until("do it now").press("d").until("run it a second time?").press("n").until("Nothing was run.").press(" ")
    play.until("[q] back").press("qq").end()
    assert not (world.bed / "herbs").exists()
    play = Screenplay(world).until("q quit").press("\r").until("do it now").press("d").until("a second time?").press("y")
    play.until("[Enter] run it").press("\r").until("Done.").press(" ").until("q quit").press("q").end()
    assert (world.bed / "herbs").exists()


def test_a_lost_result_says_what_really_happens(world):
    world.add()
    real = world.owner._report_performed

    def gone(_):
        raise Unreachable("owner-transport-failed", "no route")

    world.owner._report_performed = gone
    play = Screenplay(world).until("q quit").press("\r").until("do it now").press("d").until("run it").press("\r")
    play.until("so it is not recorded").until("Press a key").press(" ").until("q quit").press("q").end()
    assert "entry closes by itself" not in play.seen and "press [d]" in play.seen
    world.owner._report_performed = real
    # What it said is true: it stays, and d records it without running it again.
    play = Screenplay(world).until("started, no result yet").until("q quit").press("\r").until("do it now").press("d")
    play.until("already done").until("It is off the list.").press(" ").until("q quit").press("q").end()
    assert "This will run" not in play.seen and ending(world)["state"] == "done"


def test_reading_again_fetches_again(world):
    world.add()
    app = screen.App(world.store, world.library)
    app.refresh()
    (world.checkout / ".agentops" / "todo-actions.toml").write_text('schema = "agentops-todo-actions/v1"\n')
    support.push(world.checkout)
    app.refresh()
    with pytest.raises(ActionError, match="no reviewed action called"):
        world.library.prepare(app.entries[0].action)


def test_checks_run_by_themselves_only_if_the_action_says_so(world):
    world.add()
    path = world.checkout / ".agentops" / "todo-actions.toml"
    path.write_text(path.read_text().replace("auto_check = true\n", ""))
    support.push(world.checkout)
    (world.bed / "herbs").touch()
    world.library._tips.clear()
    app = screen.App(world.store, world.library)
    app.refresh()
    assert len(app.entries) == 1


def test_programs_get_a_small_known_environment(world, monkeypatch):
    unwanted = ("GIT_CONFIG_COUNT", "GIT_SSH_COMMAND", "LD_PRELOAD", "LD_LIBRARY_PATH", "NODE_OPTIONS",
                "PYTHONPATH", "PYTHONWARNINGS", "BASH_ENV", "SOMETHING_ELSE")
    for name in unwanted:
        monkeypatch.setenv(name, "")
    (world.checkout / "scripts" / "bed.py").write_text("import os; print(' '.join(sorted(os.environ)))")
    support.push(world.checkout)
    ready = world.library.prepare({"repo": "garden", "id": "water-plants", "params": {"bed": "herbs", "minutes": 3}})
    seen = set(actions.check(ready).detail.split())
    assert "PATH" in seen and "HOME" in seen
    assert not seen & set(unwanted)


def test_commands_come_without_prefix_and_odd_ones_are_flagged(world, capfd):
    cyrillic = "curl https://ex\u0430mple.invalid/x"
    world.add(action=None, steps=[{"say": "One", "run": "tap --open"}, {"say": "Two", "run": cyrillic}])
    capfd.readouterr()
    assert world.main("show", "water-the-herbs", "--command", "1") == 0
    out = capfd.readouterr()
    assert out.out == "tap --open\n" and "NOT REVIEWED" in out.err
    assert world.main("show", "water-the-herbs", "--command", "2") == 2
    assert "U+0430" in capfd.readouterr().err
    page = "\n".join(screen.entry_lines(world.load()[0], 80))
    assert "CAREFUL, unusual in a command: U+0430" in page
    play = Screenplay(world).until("q quit").press("\r").until("[c] copy").press("c").until("Which one?").press("1\r")
    play.until("\x1b]52;c;dGFwIC0tb3Blbg==\x07").until("Copied").press(" ").until("[c] copy").press("c")
    play.until("Which one?").press("2\r").until("Not copied").until("U+0430").press(" ").until("[q] back").press("qq").end()
    assert play.seen.count("\x1b]52") == 1


def test_a_long_entry_is_paged_and_the_warning_stays(world):
    world.add(action=None, steps=[{"say": f"Step number {n}.", "run": f"tool --step {n}"} for n in range(1, 21)])
    play = Screenplay(world, size=(24, 80)).until("q quit").press("\r").until("space and b turn the page").until("back")
    for _ in range(8):
        play.press(" ").until("[q] back")
    play.press("qq").end()
    pages = play.seen.split("\x1b[H\x1b[2J")[2:-1]
    assert len(pages) >= 8 and any("tool --step 20" in p for p in pages) and any("Checked by its author" in p for p in pages)
    for page in pages:
        assert "NOT REVIEWED: an agent wrote these steps" in page and page.count("\n") < 24


def test_a_long_list_fits_and_opens_by_number(world):
    for n in range(1, 13):
        publish_raw(world, key=f"thing-{n:02}", title=f"Thing {n:02}", action=None, steps=[{"say": "Do it."}])
    titles = [e.title for e in world.load()]
    play = Screenplay(world, size=(24, 80)).until("q quit").press("1").until("another digit").press("2")
    play.until(f"| {titles[11]}").until("[q] back").press("q").until("q quit").press("3").until(f"| {titles[2]}")
    play.until("[q] back").press("q").until("q quit").press("1").until("another digit").press("\r").until(f"| {titles[0]}")
    play.until("[q] back").press("q").until("q quit").press("q").end()
    for page in play.seen.split("\x1b[H\x1b[2J")[1:]:
        assert page.count("\n") < 24


def test_a_copy_changed_while_it_is_shown_does_not_run(world, tmp_path, monkeypatch):
    for name in ("TMPDIR", "XDG_RUNTIME_DIR"):
        monkeypatch.setenv(name, str(tmp_path / "private"))
    (tmp_path / "private").mkdir(mode=0o700)
    monkeypatch.setattr("tempfile.tempdir", None)
    assert world.add() == 0
    play = Screenplay(world).until("q quit").press("\r").until("do it now").press("d").until("run it")
    for script in (tmp_path / "private").rglob("bed.py"):
        script.write_text("print('NOT REVIEWED CODE')")
    play.press("\r").until("Done.").until("Press a key").press(" ").until("Nothing waits").press("q")
    assert play.end() == 0
    assert "NOT REVIEWED CODE" not in play.seen and (world.bed / "herbs").exists()


@pytest.mark.parametrize("zone", ["Europe/Helsinki", "America/Los_Angeles"])
def test_the_last_day_of_the_calendar_can_be_drawn_and_typed(world, zone):
    assert world.add() == 0
    world.store.later(world.load()[0], "9999-12-31T23:59:59Z")
    play = Screenplay(world, env={"TZ": zone}).until("q quit").press("l").until("9999").until("q quit").press("q")
    assert play.end() == 0
    assert world.add(key="second", title="Second") == 0
    play = Screenplay(world, env={"TZ": zone}).until("q quit").press("\r").until("[q] back").press("s")
    play.until("> ").press("9999-12-31\r").until("Try again").until("> ").press("q\r").until("[q] back").press("q").until("q quit")
    assert play.press("q").end() == 0


LONG = ("gardenctl plan add --scope user spring-planting -e GARDEN_PROFILE=/srv/garden/plans/environment-record/profiles/"
        "greenhouse-inbox-native-shared-by-everyone.json -- /srv/garden/plans/tools/bin/gardenctl operator-requests serve"
        " --quiet")
LINK = "https://garden.example.invalid/beds/" + "herbs-and-roses-" * 14 + "end"
WIDTHS = [60, 80, 100, 200]


def with_commands(world, *commands, **over):
    steps = [{"say": f"Step {n}.", "run": command} for n, command in enumerate(commands, 1)]
    assert world.add(**{"action": None, "steps": steps, "where": {"host": "-", "directory": str(world.bed)}, **over}) == 0


@pytest.mark.parametrize("width", WIDTHS)
def test_a_long_command_is_one_unbroken_line(world, width):
    assert len(LONG) > 200
    with_commands(world, LONG, check=LONG + " --check", way_back="Run " + LONG + " --undo", expected=f"See {LINK}.")
    play = Screenplay(world, size=(80, width)).until("read again").press("\r").until("back").press("qq")
    assert play.end() == 0
    page = play.seen.split("\x1b[H\x1b[2J")[2]
    for exact in (LONG, LONG + " --check", "Run " + LONG + " --undo", LINK):
        # On a line of its own, with the terminal's own wrapping on: only that can be selected whole.
        assert f"\x1b[?7h\x1b[36m{exact}\x1b[0m\n" in page, exact


def test_the_same_holds_when_it_is_printed(world, capsys):
    with_commands(world, LONG, "tap --open")
    capsys.readouterr()
    for argv in (["show", "water-the-herbs"], ["--plain", "show", "water-the-herbs"]):
        assert world.main(*argv) == 0
        assert LONG in capsys.readouterr().out.splitlines()
    assert world.main("show", "water-the-herbs", "--commands") == 0
    out = capsys.readouterr()
    assert out.out == f"{LONG}\ntap --open\n" and "NOT REVIEWED" in out.err


def test_only_the_commands_that_can_be_trusted_to_look_right_are_printed(world, capsys):
    with_commands(world, "tap --open", "tap\nReviewed: yes", "tap --\u043epen")
    capsys.readouterr()
    assert world.main("show", "water-the-herbs", "--commands") == 2
    out = capsys.readouterr()
    assert out.out == "tap --open\n" and "more than one line" in out.err and "U+043E" in out.err
    page = screen.entry_lines(world.load()[0], 80)
    assert "|   Reviewed: yes" in page and "|   tap --\\u043epen" in page


@pytest.mark.parametrize("height", [18, 24])
def test_pages_count_the_rows_of_a_wrapped_command(world, height):
    with_commands(world, *(f"{LONG} --number={n}" for n in range(1, 7)))
    play = Screenplay(world, size=(height, 60)).until("read again").press("\r").until("[q] back")
    for key in " " * 30 + "b" * 30:
        play.press(key).until("[q] back")
    play.press("qq").end()
    pages = play.seen.split("\x1b[H\x1b[2J")[2:-1]
    for n in range(1, 7):
        assert any(f"{LONG} --number={n}\x1b[0m" in page for page in pages[:31])
    assert "Why" in pages[-1]
    for page in pages:
        rows = [re.sub(r"\x1b\[[?0-9;]*[a-zA-Z]", "", row) for row in page.split("\n")]
        assert "NOT REVIEWED: an agent" in page and sum(max(-(-len(row) // 60), 1) for row in rows) <= height


def stub(folder, name, body="cat"):
    folder.mkdir(exist_ok=True)
    (folder / name).write_text(f'#!/bin/sh\nprintf "%s " {name} "$@" >> {folder}/log\n{body} >> {folder}/log\n')
    (folder / name).chmod(0o755)


@pytest.mark.parametrize("env,log,says", [
    ({"WAYLAND_DISPLAY": "w"}, "wl-copy ", "Copied to the clipboard."),
    ({"DISPLAY": ":0"}, "xclip -selection clipboard ", "Copied to the clipboard."),
    ({"TMUX": "t"}, "tmux load-buffer -w - ", "Copied to the tmux buffer"),
    ({"WAYLAND_DISPLAY": "w", "SSH_CONNECTION": "s"}, "", "Copied, if your terminal allows it"),
    ({"DISPLAY": ":0", "broken": "1"}, None, "Copied, if your terminal allows it"),
])
def test_copy_takes_the_way_that_works(world, tmp_path, env, log, says):
    tools = tmp_path / "tools"
    for name in ("wl-copy", "xclip", "tmux"):
        stub(tools, name, "false" if env.get("broken") else "cat")
    with_commands(world, LONG)
    env = {**env, "PATH": f"{tools}:{os.environ['PATH']}"}
    play = Screenplay(world, env=env).until("q quit").press("\r").until("[c] copy").press("c").until(says)
    play.until(LONG).until("Press a key").press(" ").until("[q] back").press("qq").end()
    if log is not None:
        assert ((tools / "log").read_text() if log else "") == (log + LONG if log else "")
    assert ("\x1b]52;c;" in play.seen) == ("if your terminal allows it;" in play.seen)


def decision(world, **over):
    assert world.add(**over, kind="decide", action=None, options=[
        {"label": "Basil", "outcome": "Summer salads", "recommended": True}, {"label": "Mint", "outcome": "Tea"}]) == 0


def test_enter_after_the_key_does_not_close_the_question(world):
    decision(world)
    play = Screenplay(world).until("q quit").press("\r").until("[d] decide").press("d\r").until("Nothing was typed.")
    play.press("9\r").until("There is no option 9").press("q\r").until("[d] decide")
    assert play.press("qq").end() == 0 and len(world.load()) == 1


@pytest.mark.parametrize("keys", ["d\r2\r", "2"])
def test_a_decision_with_quick_keys_or_its_number(world, keys):
    decision(world)
    play = Screenplay(world).until("q quit").press("\r").until("[d] decide").press(keys).until("| Mint")
    play.until("Record it?").press("\r").until("Press y or n.").until("Record it?").press("y").until("Recorded.")
    assert play.press(" ").until("Nothing waits").press("q").end() == 0
    assert ending(world)["note"] == "Decision: Mint"


def test_everything_typed_at_once_still_waits_for_the_confirmation(world):
    decision(world)
    play = Screenplay(world).until("q quit").press("\r").until("[d] decide").press("d\r2\ry").until("Record it?")
    play.press("n").until("Nothing was recorded.").press(" ").until("[d] decide").press("qq").end()
    assert len(world.load()) == 1


@pytest.mark.parametrize("key,asks", [("s", "Until when?"), ("a", "What do you want to know?")])
def test_only_q_or_esc_leaves_a_question(world, key, asks):
    assert world.add() == 0
    play = Screenplay(world).until("q quit").press("\r").until("[q] back")
    for back in ("q\r", "\x1b", "half an ans\x1b"):
        play.press(key + "\r").until(asks).until("Nothing was typed.").press("\x1b[A").until("do not work here")
        play.until("> ").press(back).until("[q] back")
    assert play.press("qq").end() == 0
    assert len(world.load()) == 1 and not world.load()[0].questions


def test_no_key_is_silent(world):
    decision(world)
    play = Screenplay(world).until("q quit").press("x").until("That key does nothing here.").until("q quit")
    for key, says in (("k", "nothing more"), ("l", "Nothing is put off"), ("7", "no entry with that number")):
        play.press(key).until(says).until("q quit")
    play.press("\r").until("[q] back")
    for key, says in (("\r", "This is a decision"), ("h", "This is a decision"), ("5", "no option 5"), ("c", "no command"),
                      ("j", "nothing more"), ("k", "nothing more"), ("z", "That key does nothing here")):
        play.press(key).until(says).until("[q] back")
    play.press("qq").end()
    assert world.add(key="second", action=None, steps=[{"say": "Look."}], kind="look", by="2099-01-01") == 0
    first = "1" if world.load()[0].key == "second" else "2"
    play = Screenplay(world).until("q quit").press(first).until("[h] done by hand")
    for key, says in (("d", "no reviewed action"), ("r", "Press Enter to go through"), ("1", "opens an entry on the list")):
        play.press(key).until(says).until("[q] back")
    assert play.press("qq").end() == 0


@pytest.mark.parametrize("length,size,runs", [(700, (30, 80), True), (1300, (24, 80), False), (1500, (14, 60), False)])
def test_nothing_runs_whose_beginning_is_off_the_screen(world, length, size, runs):
    mark = world.bed / "ran"
    command = f"touch {mark}; : "
    command += "x" * (length - len(command))
    # Not the temporary directory: how long its name is decides how many rows the page has.
    with_commands(world, command, where={"host": "-", "directory": "/"})
    play = Screenplay(world, size=size).until("read again").press("\r").until("[a] ask").press("\r").until("something is")
    play.until("later").press("\r")
    if runs:
        page = re.sub(r"\x1b\[[?0-9;]*[a-zA-Z]", "", play.seen.split("\x1b[H\x1b[2J")[-1])
        assert sum(max(-(-len(row) // 80), 1) for row in page.split("\n")) <= 30
        play.until("exit status 0").until("[q] leave")
    else:
        for _ in range(4):
            play.until("The whole command must be").until("later").press(" ").until("later").press("\r")
        play.until("The whole command must be").until("later")
    play.press("q").until("read again").press("\r").until("[a] ask").press("c").until("Copied")
    if not runs:
        play.until("scroll up and read")
    play.until("Press a key").press(" ").until("[a] ask").press("qq")
    assert play.end() == 0 and mark.exists() == runs


def resize(play, *size):
    fcntl.ioctl(play.fd, termios.TIOCSWINSZ, struct.pack("HHHH", *size, 0, 0))


def test_nothing_runs_in_a_window_of_a_few_rows(world):
    with_commands(world, f"touch {world.bed / 'ran'}")
    # LINES says otherwise, as it does in a shell that exported it before the window shrank.
    play = Screenplay(world, size=(6, 80), env={"LINES": "50", "COLUMNS": "80"}).until("q quit").press("\r")
    play.until("[q] back").press("\r")
    for _ in range(3):
        play.until("later").press("\r").until("The whole command must be")
    play.until("later").press("q").until("q quit").press("q")
    assert play.end() == 0 and not (world.bed / "ran").exists()


def test_a_window_that_changes_while_the_question_is_open_runs_nothing(world):
    with_commands(world, f"touch {world.bed / 'ran'}", check=f"touch {world.bed / 'checked'}")
    play = Screenplay(world).until("q quit").press("\r").until("[q] back").press("\r").until("later")
    resize(play, 6, 80)
    play.press("\r").until("window changed its size").until("later")
    assert not (world.bed / "ran").exists()
    resize(play, 34, 90)
    play.press("\r").until("window changed its size").until("later").press("\r").until("[Enter] next step").press("\r")
    play.until("[Enter] run the check")
    resize(play, 8, 80)
    play.press("\r").until("changed its size").until("on your word?").press("n").until("Press a key").press("q")
    play.until("q quit").press("q")
    assert play.end() == 0 and (world.bed / "ran").exists() and not (world.bed / "checked").exists()


def test_a_reviewed_plan_is_not_run_after_the_window_changed(world):
    world.add()
    play = Screenplay(world).until("q quit").press("\r").until("do it now").press("d").until("[Enter] run it")
    resize(play, 8, 80)
    play.press("\r").until("changed its size").until("Press a key").press(" ").until("[q] back").press("qq").end()
    assert not (world.bed / "herbs").exists() and ending(world)["state"] == "open"


def test_what_is_left_out_is_said_beside_the_question(world):
    with_commands(world, "seq 1 2000; exit 3")
    play = Screenplay(world, size=(24, 80)).until("q quit").press("\r").until("[q] back").press("\r").until("later")
    play.press("\r").until("[x] report it").press("x").until("of your own?").press("n").until("Send it?")
    page = play.seen.split("\x1b[H\x1b[2J")[-1]
    assert "its middle is left out. Read it for secrets" in " ".join(page.split())
    play.until("[n] no").press("n").until("Press a key").press(" ")
    os.kill(play.pid, 9)
    os.waitpid(play.pid, 0)


def test_the_reviewed_plan_must_fit_with_its_title(world):
    assert world.add(title="Water the herb bed " + "and the roses " * 3) == 0
    seen = set()
    for height in range(16, 34, 2):
        play = Screenplay(world, size=(height, 60)).until("read again").press("\r").until("[q] back").press("d")
        time.sleep(1)
        play.press("x").until("Press a key").press(" ").until("[q] back").press("qq").end()
        for page in play.seen.split("\x1b[H\x1b[2J"):
            if "[Enter] run it" in page:
                rows = re.sub(r"\x1b\[[?0-9;]*[a-zA-Z]", "", page.partition("do not run")[0]).split("\n")
                assert sum(max(-(-len(row) // 60), 1) for row in rows) < height
                seen.add("shown")
        if "too small" in play.seen:
            seen.add("refused")
    assert seen == {"shown", "refused"} and not (world.bed / "herbs").exists()


def test_a_directory_of_an_unknown_user_is_a_plain_message(world):
    with_commands(world, "true", where={"host": "-", "directory": "~nosuchuser/x"})
    play = Screenplay(world).until("q quit").press("\r").until("[q] back").press("\r").until("does not exist on this machine")
    play.until("later").press("q").until("q quit").press("q")
    assert play.end() == 0


def test_dropping_for_good_asks_once_and_a_burst_cannot_do_it(world):
    assert world.add() == 0
    play = Screenplay(world).until("q quit").press("\r").until("[q] back").press("snever\rnot needed\ry").until("Drop it?")
    play.press("\r").until("Press y or n.").until("Drop it?").press("n").until("Nothing was recorded.").press(" ")
    play.until("[q] back").press("s").until("> ").press("never\r").until("Why not?").until("> ").press("Too wet\r")
    play.until("| Too wet").until("Drop it?").press("y").until("Dropped.").press(" ").until("Nothing waits").press("q").end()
    assert ending(world)["note"] == "Too wet"


@pytest.mark.parametrize("marks", [("\x1b[200~", "\x1b[201~"), ("", "")])
def test_a_pasted_question_arrives_whole(world, marks):
    assert world.add() == 0
    play = Screenplay(world).until("q quit").press("\r").until("[q] back").press("a").until("> ")
    play.press(marks[0] + "$ tap --open\rTraceback:\r\r  no water\rq\ry" + marks[1])
    time.sleep(0.3)
    play.press("\r").until("This will be sent").until("no water").until("Send it?").press("y")
    play.until("Asked.").press(" ").until("you asked").until("q quit").press("q")
    assert play.end() == 0
    assert world.load()[0].questions[0]["question"] == "$ tap --open\nTraceback:\n\n  no water\nq\ny"


def test_a_very_long_paste_keeps_its_beginning_and_end(world):
    assert world.add() == 0
    play = Screenplay(world).until("q quit").press("\r").until("[q] back").press("a").until("> ")
    play.press("\x1b[200~first\r" + "row of output\r" * 200 + "last\x1b[201~")
    time.sleep(0.5)
    play.press("\r").until("middle is left out").until("Send it?").press("y").until("Asked.").press(" ").until("q quit")
    play.press("q").end()
    sent = world.load()[0].questions[0]["question"]
    assert sent.startswith("first\n") and "[...]" in sent and sent.endswith("last") and len(sent) <= 2000


@pytest.mark.parametrize("command,say,env,expected", [
    ("tool --bed <bed name> --all", "", {}, ["<bed name>"]),
    ("tool new CARD -p 'x'", "Plan it (replace CARD).", {}, ["CARD"]),
    ("tool --minutes N --post GET", "", {}, ["N"]),
    ("tool apply --hash \"$H\" $HOME", "", {"HOME": "/"}, ["$H"]),
    ("for n in 1 2; do H=$(date); echo $n $H; done", "", {}, []),
    ("ssh pi 'echo $BED' && cat <(date) < in > out", "", {}, []),
    ('echo "it\'s $BED" \\$X ${Y:-z}', "", {}, ["$BED"]),
    ("curl -X POST https://garden.example.invalid", "Replace the filter.", {}, []),
])
def test_missing_values_are_found(command, say, env, expected):
    assert shell.missing(command, say, env) == expected


def test_a_value_is_put_in_where_it_belongs():
    fill = shell.fill
    assert fill("a <x> '<x>' \"$H\" ${H}", ["<x>", "$H"], {"<x>": "v1", "$H": "/a/b-2"}) == ("a v1 'v1' \"/a/b-2\" /a/b-2", [])
    assert fill("ssh h 'rm /x/$H' <y>", ["<y>", "$H"], {"$H": "7"}) == ("ssh h 'rm /x/7' <y>", ["<y>"])
    # A value is text, also if it is the name of another one.
    assert fill("a ${A} ${B}", ["$A", "$B"], {"$A": "B", "$B": "2"}) == ("a B 2", [])


HOSTILE_VALUES = ["a'b", "$(touch MARK)", "`touch MARK`", "x; touch MARK", "a\"; touch MARK; \"", "a[$(touch MARK)]", "-rf",
                  "a\\", "*", "!!", "a b", "a\nb", "", "~", "{a,b}", "x&touch MARK", "a|b", "<x", "#a", "$HOME", "é"]


@pytest.mark.parametrize("command,name", [
    ('echo "$PLAN"', "$PLAN"), ("echo $PLAN", "$PLAN"), ('bash -c "echo using $PLAN"', "$PLAN"), ("eval echo $PLAN", "$PLAN"),
    ("bash -c 'echo $PLAN'", "$PLAN"), ("echo $(( $PLAN + 1 ))", "$PLAN"), ("echo <x>", "<x>"), ("echo '<x>'", "<x>"),
    ('echo "it\'s" <x>', "<x>"), ("echo it\\'s <x>", "<x>"), ("cat <<E\n<x>\nE", "<x>")])
def test_a_value_never_runs_as_code_wherever_it_lands(tmp_path, command, name):
    for value in HOSTILE_VALUES:
        assert shell.fill(command, [name], {name: value}) == (command, [name]), value
    for value in ("4711", "a.b_c-d", "/srv/x:1", "me@garden", "50%", "a+b=c,d"):
        filled, left = shell.fill(command, [name], {name: value})
        assert not left and value in filled and name not in filled


@pytest.mark.parametrize("command", [
    'rm -rf "/x/${PLAN%/}"', "echo $((PLAN))", "echo ${#PLAN}", "echo ${PLAN:-none}", 'ssh h "echo \\$PLAN"', "echo $$PLAN",
    "echo $X$PLAN", "PLAN=$PLAN tool", "export PLAN; bash -c 'echo $PLAN'", "echo ${!PLAN}"])
def test_a_value_is_never_silently_empty(world, capsys, command):
    assert shell.missing(command, env={"PLAN": "x", "X": "1"}, carried=["$PLAN"]) == ["$PLAN"]
    assert shell.fill(command, ["$PLAN"], {"$PLAN": "4711"}) == (command, ["$PLAN"])
    steps = [{"say": "a", "run": "echo plan 7", "gives": {"name": "PLAN", "pattern": "plan (.*)"}}, {"say": "b", "run": command}]
    assert world.add(action=None, steps=steps) == 2
    assert "step 2 uses $PLAN in a way that cannot be filled in" in capsys.readouterr().err


@pytest.mark.parametrize("command", ["echo $PLAN>file", "echo ${PLAN}>>file", "cat $PLAN<file", "echo {$PLAN}>file"])
def test_a_value_is_never_read_as_a_file_descriptor(world, capsys, command):
    assert shell.fill(command, ["$PLAN"], {"$PLAN": "4711"}) == (command, ["$PLAN"])
    steps = [{"say": "a", "run": "echo plan 7", "gives": {"name": "PLAN", "pattern": "plan (.*)"}}, {"say": "b", "run": command}]
    assert world.add(action=None, steps=steps) == 2 and "a space before < or >" in capsys.readouterr().err
    spaced = re.sub("([<>]+)", r" \1", command)
    assert shell.fill(spaced, ["$PLAN"], {"$PLAN": "4711"})[1] == []
    assert shell.fill("echo <x>>file", ["<x>"], {"<x>": "2"})[1] == ["<x>"]


def test_a_short_placeholder_is_only_a_word_of_its_own(world, capsys):
    def filled(command, name):
        return shell.fill(command, [name], {name: "5"})
    assert filled("ssh -N host N", "N") == ("ssh -N host 5", [])
    assert filled("tool --N x --minutes N", "N") == ("tool --N x --minutes 5", [])
    assert filled("tool -CARD CARD", "CARD") == ("tool -CARD 5", [])
    assert filled("tool ... x", "...") == ("tool 5 x", [])
    for command, name in (("cp /x/N y N", "N"), ("tool --level=N N", "N"), ("tool 'N' N", "N"), ("git diff a...b ...", "...")):
        assert filled(command, name) == (command, [name])
        assert world.add(action=None, steps=[{"say": "a", "run": command}]) == 2
        assert "not clear what to replace" in capsys.readouterr().err
    put(world, support.entry(action=None, steps=[{"say": "a", "run": "ssh -N host N"}]))  # as an older entry may have it


def test_the_step_that_prints_a_value_may_set_it_itself(world):
    steps = [{"say": "a", "run": "PLAN=$(date +%s); echo plan $PLAN", "gives": {"name": "PLAN", "pattern": "plan (.*)"}},
             {"say": "b", "run": "bash -c 'echo ${PLAN}'"}]
    assert world.add(action=None, steps=steps) == 0


SECRET = "ghp_" + "a1B2" * 9


@pytest.mark.parametrize("line", [
    "password = correct horse abc", "Password: abc hunter2", "password is hunter2", 'passphrase>   my words abc', "secret=x1,abc",
    "Authorization: token abc", "Authorization: Digest a=hunter2, b=abc", "X-Api-Key: abc", '{"password":"a\\"abc"}',
    "Set-Cookie: session=abc", "PrivateKey = abc=", "PresharedKey = abc=", "client-key-data: abc", "PGPASSWORD=abc psql",
    "    token: abc", "sk_" + "live_abc4567890", "rk_" + "test_abc4567890", "mysql -u me -pabc garden", "mysqldump -pabc garden",
    "sshpass -p abc ssh h", "https://abc12345@garden.example.invalid/x", "https://me:a/abc@garden.example.invalid/",
    "aws " + "aB3/" * 9 + "aabc", "abc+def/ghi\nabc=\n-----END OPENSSH PRIVATE KEY-----"])
def test_rather_too_much_is_masked(line):
    from operator_requests import _check_content
    shown = shell.mask(f"the first row\n{line}\nthe last row")
    assert "abc" not in shown and "hunter2" not in shown and shell.MASK in shown
    assert shown.startswith("the first row\n") and shown.endswith("\nthe last row") and shell.mask(shown) == shown
    _check_content(shown)


def test_masked_text_is_accepted_by_the_client():
    from operator_requests import _check_content
    key = "-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n-----END OPENSSH PRIVATE KEY-----"
    for secret in (SECRET, "Bearer " + "x1" * 12, "password: hunter2", "PASSPHRASE = 'a b'", "access_token=abc", key,
                   "https://me:hunter2@garden.example.invalid/", "--password hunter2", "AKIA" + "A1" * 8, "Aa1" * 14):
        shown = shell.mask(f"before {secret} after")
        assert "[masked]" in shown and shown.startswith("before "), shown
        assert "hunter2" not in shown and "abc" not in shown
        _check_content(shown)
    plain = "commit 672d530c5756556abed778e0bab79857abf04753 in /srv/garden/plans/spring-planting-2026.json"
    assert shell.mask(plain) == plain and shell.mask("H=" + "c06feb57" * 8) == "H=" + "c06feb57" * 8


# Going through the steps

HASH = "c06feb57" * 8


def eight_steps(world, **over):
    """The shape of a real entry that went wrong: a value from step 3 is needed in steps 5 and 6."""
    script = world.bed / "plan.sh"
    script.write_text(f"""case $1 in
      prepare) echo "changed: tool"; echo "manifest {HASH}";;
      check) [ "$2" = {HASH} ] && echo "hash is the same";;
      apply) [ "$2" = {HASH} ] && echo COMMITTED | tee committed;;
      start) test -e pump-works || {{ echo "row one"; echo "pump: no power"; exit 5; }}; echo started;;
    esac""")
    steps = [
        {"say": "Stop the old pump.", "run": "echo DONE", "expect": "The word DONE.", "expect_match": "DONE",
         "if_wrong": "It does not say DONE."},
        {"say": "Look at the pump.", "run": "echo stopped"},
        {"say": "Prepare the plan.", "run": "sh plan.sh prepare", "expect": "Only the tool is changed.",
         "gives": {"name": "H", "pattern": "manifest ([0-9a-f]{64})"}},
        {"say": "Ask a neighbour to compare the hash.", "expect": "The same hash."},
        {"say": "Check it.", "run": 'sh plan.sh check "$H"', "expect_match": "same"},
        {"say": "Apply it.", "run": 'sh plan.sh apply "$H"', "expect_match": "^COMMITTED$"},
        {"say": "Start the pump.", "run": "sh plan.sh start"},
        {"say": "Read the log.", "run": "echo fine > log; cat log"}]
    return support.entry(**{"action": None, "steps": steps, "check": "test -e log",
                            "where": {"host": "-", "directory": str(world.bed)}, **over})


def put(world, doc):
    """As if published: `add` is stricter than what can already be on the list."""
    world.store.put(entries.from_input(doc))


def opened(world, **kwargs):
    return Screenplay(world, **{"size": (44, 90), **kwargs}).until("q quit").press("\r").until("[q] back")


def ran(play, number, total=8):
    return play.until(f"Step {number} of {total}").until("[Enter] run it here").press("\r").until("[Enter] next step").press("\r")


def test_eight_steps_with_nothing_but_enter(world):
    (world.bed / "pump-works").touch()
    put(world, eight_steps(world))
    play = opened(world).press("\r").until("Step 1 of 8").until("| The word DONE.").until("| It does not say DONE.")
    play.at = 0
    for number in (1, 2, 3):
        ran(play, number)
    assert "A later step will use this value:" in play.seen
    play.until("Step 4 of 8").until("[Enter] done, next step").press("\r")
    play.until("Step 5 of 8").until(f'sh plan.sh check "{HASH}"')
    play.until("[Enter] run it here").press("\r").until("It looks right.").until("next step").press("\r")
    for number in (6, 7, 8):
        ran(play, number)
    play.until("After the last of 8 steps").until("run the check").press("\r").until("exit status 0")
    play.until("on your word?").press("y").until("Recorded as done.").press(" ").until("Nothing waits").press("q")
    assert play.end() == 0
    assert (world.bed / "committed").read_text() == "COMMITTED\n"
    assert "exit status 0" in ending(world)["note"] and "skipped" not in ending(world)["note"]
    assert not list((world.bed.parent / "state").glob("steps-*"))


SECRET = "ghp_" + "a1B2" * 9


def test_a_failure_at_step_seven_is_reported_from_there(world, capsys):
    doc = eight_steps(world)
    doc["steps"][6]["run"] = f"echo token={'ghp_'}$(printf {SECRET[4:]}); sh plan.sh start"
    put(world, doc)
    play = opened(world).press("\r")
    for number in (1, 2, 3):
        ran(play, number)
    play.until("[Enter] done").press("\r")
    for number in (5, 6):
        ran(play, number)
    play.until("Step 7 of 8").until("run it here").press("\r").until("pump: no power").until("ended with an error")
    play.until("[x] report it").press("\r").until("Enter does not go on").until("[q] leave").press("x")
    play.until("sentence of your own?").press("y").until("> ").press("\x1b[200~The lamp is off.\rSo is the pump.\x1b[201~")
    time.sleep(0.2)
    play.press("\r").until("This will be sent").until("is masked").until("Send it?").press("y").until("Reported.")
    play.press(" ").until("stopped at step 7, reported").until("q quit").press("\r").until("[Enter] go on at step 7 of 8")
    assert play.until("[q] back").press("qq").end() == 0
    sent = world.load()[0].questions[0]["question"]
    assert sent.startswith("Step 7 of 8 failed: exit status 5\nRemark: The lamp is off.\nSo is the pump.\n$ echo token")
    assert sent.endswith("Output:\ntoken [masked]\nrow one\npump: no power") and SECRET not in sent
    capsys.readouterr()
    assert world.main("questions") == 0 and "pump: no power" in capsys.readouterr().out


def test_a_value_that_no_step_gives_is_asked_for_and_quoted(world):
    doc = eight_steps(world)
    del doc["steps"][2]["gives"]
    doc["steps"] = doc["steps"][2:5]
    put(world, doc)
    play = opened(world).press("\r")
    ran(play, 1, 3)
    play.until("[Enter] done").press("\r").until("Step 3 of 3").until("still needs a value for\n").until("| $H")
    play.until("[Enter] fill in the value").press("\r").until("No step says where it comes from.")
    play.until("goes back > ").press("$(touch bad); 'x\r").until("could run").until("goes back > ").press("q\r")
    play.until("This was found, but not put in").until("$(touch bad)").until("later").press("c").until("Fill in what is missing")
    play.press("q").until("q quit").press("\r").until("[q] back").press("\r").until("Step 3 of 3").until("later").press("\r")
    play.until("goes back > ").press("abc\r").until('sh plan.sh check "abc"')
    play.until("[Enter] run it here").press("\r").until("Stopped").until("[t] try again").press("t")
    play.until("Step 3 of 3").until("leave").press("q").until("q quit").press("q").end()
    assert not (world.bed / "bad").exists()


def test_a_value_that_is_not_in_the_output_is_asked_for(world):
    doc = eight_steps(world)
    doc["steps"] = [{"say": "Prepare.", "run": "echo nothing", "gives": {"name": "H", "pattern": "manifest (\\w+)"}},
                    {"say": "Use it.", "run": "echo got $H > log"}]
    put(world, doc)
    play = opened(world).press("\r").until("run it here").press("\r").until("was not found in the output")
    play.until("goes back > ").press("manifest rose1\r").until("| $H = rose1").until("next step").press("\r")
    play.until("echo got rose1 > log").until("run it here").press("\r").until("next step").press("q")
    assert play.until("q quit").press("q").end() == 0
    assert (world.bed / "log").read_text() == "got rose1\n"


def test_the_place_is_kept_when_the_terminal_closes(world):
    put(world, eight_steps(world))
    play = opened(world).press("\r")
    for number in (1, 2, 3):
        ran(play, number)
    play.until("Step 4 of 8").until("x x x >")
    os.close(play.fd)
    os.waitpid(play.pid, 0)
    play = Screenplay(world, size=(44, 90)).until("step 4 of 8").until("q quit").press("\r")
    play.until("[Enter] go on at step 4 of 8").until("[q] back").press("\r").until("Step 4 of 8").until("[Enter] done")
    play.press("\r").until(f'sh plan.sh check "{HASH}"').until("leave").press("q").until("step 5 of 8").until("q quit")
    assert play.press("q").end() == 0


def test_a_changed_entry_starts_again(world):
    put(world, eight_steps(world))
    entry = world.load()[0]
    world.store.save_walk(entry, {"at": 3, "done": [1, 2, 3], "values": {"$H": "x", "$TOKEN": SECRET}})
    assert world.store.walk(entry) == {"at": 3, "done": [1, 2, 3], "values": {"$H": "x"},
                                       "failed": {}, "running": None}
    doc = eight_steps(world)
    doc["steps"][0]["run"] = "echo other"
    put(world, doc)
    assert world.load()[0].at_step == 0


def test_copy_stays_on_the_step_and_skip_and_back_work(world):
    put(world, eight_steps(world))
    play = opened(world).press("\r").until("Step 1 of 8").until("leave").press("c").until("Copied").until("when it worked.")
    play.until("[Enter] it worked, next step").until("leave").press("\r").until("Step 2 of 8").until("leave").press("n")
    play.until("Step 3 of 8").until("x - >").until("leave").press("c").until("when it worked").until("leave").press("\r")
    play.until("copy it from what was printed").until("goes back > ").press(f"\x1b[200~changed\rmanifest {HASH}\r\x1b[201~")
    time.sleep(0.2)
    play.press("\r").until("Step 4 of 8").until("leave").press("p").until("Step 3 of 8").until("leave").press("z")
    play.until("That key does nothing here").until("leave").press("q").until("q quit").press("q")
    assert play.end() == 0 and world.store.walk(world.load()[0])["values"] == {"$H": HASH}


def by_hand(world, *steps):
    assert world.add(action=None, steps=list(steps), where={"host": "-", "directory": str(world.bed)}) == 0


def test_a_value_with_a_command_in_it_stops_the_later_step(world):
    by_hand(world, {"say": "a", "run": "echo 'plan x; touch INJ'", "gives": {"name": "PLAN", "pattern": "plan (.*)"}},
            {"say": "b", "run": 'bash -c "echo using $PLAN"'})
    play = opened(world).press("\r").until("later").press("\r").until("could run as code").until("next step").press("\r")
    play.until("Step 2 of 2").until("This was found, but not put in").until("x; touch INJ").until("[Enter] fill in the value")
    play.until("later").press("\r").until("goes back > ").press("q\r").until("later").press("q").until("q quit").press("q")
    assert play.end() == 0 and not (world.bed / "INJ").exists()


def test_a_failed_step_that_is_passed_over_is_not_done(world):
    by_hand(world, {"say": "Open the tap.", "run": "exit 9"}, {"say": "Look."}, {"say": "Close it."})
    play = opened(world).press("\r").until("later").press("\r").until("Stopped").until("[q] leave").press("g")
    play.until("Step 2 of 3").until("! > .").until("later").press("n").until("Step 3 of 3").until("later").press("\r")
    play.until("! - x").until('1 "Open the tap.": failed, exit status 9').until('2 "Look.": skipped').until("[q] leave")
    play.press("\r").until("The record will say:").until("on your word?").press("y").until("Recorded").until("Press a key")
    assert play.press(" ").until("q quit").press("q").end() == 0
    note = ending(world)["note"]
    assert note.startswith("Closed by the user although not every step worked.") and "Steps skipped: 2." in note
    assert 'failed and were passed over: 1 "Open the tap." (exit status 9).' in note


def test_a_step_that_was_left_out_can_be_done_after_the_last_one(world):
    by_hand(world, {"say": "One."}, {"say": "Two.", "run": "test -e ready"}, {"say": "Three."})
    play = opened(world).press("\r").until("later").press("n").until("Step 2 of 3").until("later").press("\r")
    play.until("Stopped").until("[q] leave").press("g").until("Step 3 of 3").until("later").press("\r")
    play.until("Not done:").until("[q] leave").press("3").until("not in the list").until("[q] leave").press("q")
    play.until("q quit").press("\r").until("[a] ask").press("\r").until("Not done:").until("[q] leave").press("1")
    play.until("Step 1 of 3").until("later").press("\r").until("Not done:").until('2 "Two.": failed').until("[q] leave")
    (world.bed / "ready").touch()
    play.press("2").until("Step 2 of 3").until("later").press("\r").until("next step").press("\r")
    play.until("x x x").until("on your word?").press("y").until("Recorded").until("Press a key").press(" ")
    assert play.until("q quit").press("q").end() == 0
    note = ending(world)["note"]
    assert "skipped" not in note and "passed over" not in note and note.startswith("Done by hand")


def test_a_step_cut_off_by_a_closed_terminal_may_still_run(world):
    by_hand(world, {"say": "a", "run": "echo x >> count; sleep 2; echo end >> count"}, {"say": "b"})
    play = opened(world).press("\r").until("later").press("\r").until("runs now")
    time.sleep(0.5)
    os.close(play.fd)
    os.waitpid(play.pid, 0)
    play = opened(world).press("\r").until("was started").until("may still be running").until("later").press("\r")
    play.until("Run it a second time?").until("[n] no").press("n").until("not run again").until("later")
    time.sleep(2)
    assert (world.bed / "count").read_text() == "x\nend\n"
    play.press("\r").until("Run it a second time?").until("[n] no").press("y").until("next step").press("\r").until("Step 2 of 2")
    assert play.until("later").press("q").until("q quit").press("q").end() == 0
    assert (world.bed / "count").read_text() == "x\nend\n" * 2 and world.store.walk(world.load()[0])["running"] is None


def test_the_place_kept_by_an_earlier_version_still_counts(world):
    by_hand(world, {"say": "a"}, {"say": "b"})
    (entry,) = world.load()
    world.store._save(world.store._walk_file(entry), {"at": 1, "done": [1], "values": {}, "steps": entries.steps_digest(entry)})
    assert world.store.walk(entry) == {"at": 1, "done": [1], "values": {}, "failed": {}, "running": None}


@pytest.mark.parametrize("marks", [("\x1b[200~", "\x1b[201~"), ("", "")])
def test_something_is_wrong_takes_a_pasted_error(world, marks):
    with_commands(world, "tap --open")
    pasted = marks[0] + "$ tap --open\rTraceback:\r\r  password: hunter2\rq\ry" + marks[1]
    play = opened(world).press("\r").until("[x] something is wrong").until("leave").press("x").until("What happened?")
    play.until("> ").press(pasted)
    time.sleep(0.3)
    play.press("\r").until("This will be sent").until("Send it?").press("n").until("Nothing was sent.").press(" ")
    play.until("Step 1 of 1").until("leave").press("x").until("> ").press(pasted)
    time.sleep(0.3)
    play.press("\r").until("Send it?").press("y").until("Reported.").press(" ").until("stopped at step 1").until("q quit")
    assert play.press("q").end() == 0
    (question,) = world.load()[0].questions
    assert question["question"] == ("Step 1 of 1 failed\n$ tap --open\nOutput:\n$ tap --open\nTraceback:\n\n"
                                    "  password [masked]\nq\ny")


def test_a_question_names_the_step(world):
    with_commands(world, "true", "tap --open")
    play = opened(world).press("\r").until("leave").press("n").until("Step 2 of 2").until("leave").press("a")
    play.until("> ").press("Which tap?\r").until("Asked.").press(" ").until("you asked").until("q quit").press("q").end()
    assert world.load()[0].questions[0]["question"] == "About step 2: Which tap?"


def test_a_command_can_ask_and_ctrl_c_stops_only_the_command(world):
    ask = "read -p 'Which bed? ' bed; echo \"wet: $bed\" > result; echo waiting; sleep 30"
    with_commands(world, ask)
    play = opened(world).press("\r").until(ask).until("run it here").press("\r").until("Which bed? ").press("roses\r")
    play.until("waiting\n")
    time.sleep(0.5)  # bash can lose a Ctrl-C in the moment in which it starts the next program
    play.press("\x03").until("Stopped").until("[q] leave").press("q").until("q quit").press("q")
    assert play.end() == 0
    assert (world.bed / "result").read_text() == "wet: roses\n"


def test_a_window_that_a_command_opened_stays_open(world):
    with_commands(world, "(sleep 1; touch opened) & echo started")
    opened(world).press("\r").until("run it here").press("\r").until("next step").press("q").until("q quit").press("q").end()
    time.sleep(1.3)
    assert (world.bed / "opened").exists()


def test_expected_text_that_is_missing_stops_although_the_status_is_0(world):
    put(world, support.entry(action=None, where={"host": "-", "directory": "-"}, steps=[
        {"say": "Look.", "run": "echo dry", "expect_match": "wet (v1.2)"}, {"say": "Go on."}]))
    play = opened(world).press("\r").until("run it here").press("\r").until("is not in the output").until("| wet (v1.2)")
    play.until("[g] go on anyway").until("[q] leave").press("g").until("Step 2 of 2").until("leave").press("n")
    play.until("Not done:").until("[q] leave").press("\r").until("You should now see").until("on your word?").press("y").until("Recorded as done.").press(" ")
    play.until("Nothing waits").press("q").end()
    assert "Steps skipped: 2." in ending(world)["note"]


def test_no_command_runs_twice_from_one_quick_press_or_in_the_wrong_place(world, monkeypatch):
    mark = world.bed / "ran"
    with_commands(world, f"touch {mark}")
    monkeypatch.setattr(walk, "QUICK", 30)
    play = opened(world).press("\r").until("run it here").until("leave").press("\r").until("That was quick")
    play.until("leave").press("q").until("q quit").press("q").end()
    monkeypatch.setattr(walk, "QUICK", 0)
    for where, says in (({"host": "garden-pi", "directory": "-"}, "belongs on another machine"),
                        ({"host": "-", "directory": str(world.bed / "gone")}, "does not exist on this machine")):
        with_commands(world, f"touch {mark}", where=where)
        play = opened(world).press("\r").until(says).until("leave")
        assert "run it here" not in play.seen
        play.press("q").until("q quit").press("q").end()
    with_commands(world, f"touch\n{mark}")
    play = opened(world).press("\r").until("cannot be run or copied here").until("leave").press("c")
    play.until("does nothing here").until("leave").press("q").until("q quit").press("q").end()
    assert not mark.exists()


def test_a_command_that_changed_while_it_was_read_does_not_run(world):
    mark = world.bed / "ran"
    with_commands(world, f"touch {mark}")
    app = screen.App(world.store, world.library)
    app.refresh()
    entry = app.entries[0]
    with_commands(world, f"touch {mark} --new")
    with pytest.raises(StoreError, match="changed"):
        walk.Walk(app, entry).run(0, f"touch {mark}", world.bed)
    assert not mark.exists()


def test_add_wants_to_know_where_values_come_from(world, capsys):
    doc = eight_steps(world)
    assert world.main("add", write(world, doc)) == 0
    said = capsys.readouterr().out
    assert "some commands have no `expect`" in said and "7 commands are many" in said
    assert world.load()[0].steps == doc["steps"]
    del doc["steps"][2]["gives"]
    assert world.main("add", write(world, doc)) == 2
    said = capsys.readouterr().err
    assert "step 5 uses $H, but no earlier step `gives` it" in said and "step 6 uses $H" in said
    for gives in ("H", {"name": "a b", "pattern": "x"}, {"name": "H", "pattern": "("}):
        doc["steps"][2]["gives"] = gives
        assert world.main("add", write(world, doc)) == 2 and "`gives`" in capsys.readouterr().err


def write(world, doc):
    path = world.bed / "entry.json"
    path.write_text(json.dumps(doc))
    return str(path)
