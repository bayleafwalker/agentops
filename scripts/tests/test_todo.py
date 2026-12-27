"""`agentops todo`: hostile text, reviewed actions only, honest recording, and the screens."""
from __future__ import annotations

import io
import json
import os
import pty
import re
import select
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import todo  # noqa: E402
import todo_support as support  # noqa: E402
from operator_todo import actions, entry as entries, screen, text  # noqa: E402
from operator_todo.actions import ActionError, Config, Library  # noqa: E402
from operator_todo.store import Owner, Store, StoreError, Unreachable  # noqa: E402

HOSTILE = "Pay\x1b[2J\x1b[H\x1b]0;evil\x07 now\x1b[8m\u202egnp.exe\u200b\x9b1m\x00\r"


@pytest.fixture
def world(tmp_path, monkeypatch):
    checkout = support.garden(tmp_path)
    (tmp_path / "bed").mkdir()
    monkeypatch.setenv("DEMO_GARDEN", str(tmp_path / "bed"))
    for name in ("CLAUDECODE", "CLAUDE_CODE_CHILD_SESSION", "CODEX_THREAD_ID", "CODEX_SANDBOX", "AI_AGENT", "OPENCODE",
                 "CLAUDE_CODE_SESSION_ID"):
        monkeypatch.delenv(name, raising=False)
    owner = support.FakeOwner()
    config = Config(remotes=[str(tmp_path / "server") + "/"], workspace=tmp_path / "workspace", default_item=7)
    library = Library(config, tmp_path / "cache")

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
    yield w
    library.close()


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
    found, others = world.store.load()
    assert found == [] and len(others) == 1
    assert "\x1b" not in screen.outside_words(others[0], 80)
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
    ('run = ["sh", "-c", "echo {x}"]', "no shell command lines"),
    ('run = ["bash", "-euc", "id"]', "no shell command lines"),
    ('run = ["/bin/sh"]', "must start with a program name"),
    ('run = ["../evil"]', "must start with a program name"),
    ('run = ["cat", "@/../../etc/passwd"]', "cannot hold a parameter or .."),
    ('run = ["cat", "@/{x}"]', "cannot hold a parameter or .."),
    ('run = ["echo", "{y}"]', "unknown parameters: y"),
    ('command = "id"', "unknown fields: command"),
    ('needs_key = "yes"', "true or false"),
])
def test_bad_action_files_are_refused(change, says):
    raw = ('schema = "agentops-todo-actions/v1"\n[actions.a]\neffect = "E."\nway_back = "W."\ncheck = ["true"]\n'
           + change + '\n[actions.a.params.x]\ntype = "text"\npattern = ".*"\nmax_length = 9\n')
    with pytest.raises(ActionError, match=re.escape(says)):
        actions.parse(raw)


def test_parameters_are_never_a_shell_line_a_flag_or_a_path(world):
    path = world.checkout / ".agentops" / "todo-actions.toml"
    path.write_text(path.read_text() + '\n[actions.say]\neffect = "Says it."\nway_back = "None."\n'
                    'check = ["printf", "%s", "{words}"]\n[actions.say.params.words]\ntype = "text"\n'
                    'pattern = ".*"\nmax_length = 60\n')
    support.push(world.checkout)
    for value in ("$(id) `id` ; id | cat > /tmp/x", "@/scripts/bed.py"):
        ready = world.library.prepare({"repo": "garden", "id": "say", "params": {"words": value}}, fresh=True)
        assert ready.argv("check")[-1] == value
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
    ready = world.library.prepare(wanted, fresh=True)
    assert "forged" not in (ready.root / "scripts" / "bed.py").read_text()
    for url in ("https://example.invalid/evil/garden.git", str(tmp_path / "server") + "/../x/garden.git",
                "ext::sh -c id"):
        support.git(world.checkout, "remote", "set-url", "origin", url)
        with pytest.raises(ActionError, match="not on your list"):
            world.library.fetch("garden")


def test_no_allowed_servers_means_no_actions(world):
    world.config.remotes = []
    with pytest.raises(ActionError, match="not on your list"):
        world.library.prepare({"repo": "garden", "id": "water-plants", "params": {}})


def test_a_check_only_says_yes_with_zero_and_no_with_one(world):
    path = world.checkout / ".agentops" / "todo-actions.toml"
    parts = {"yes": '["true"]', "no": '["false"]', "odd": '["python3", "-c", "raise SystemExit(3)"]',
             "slow": '["sleep", "9"]', "gone": '["no-such-program-here"]'}
    path.write_text('schema = "agentops-todo-actions/v1"\n' + "".join(
        f'[actions.{k}]\neffect = "E."\nway_back = "W."\ncheck = {v}\ncheck_seconds = 1\n' for k, v in parts.items()))
    support.push(world.checkout)
    world.library.fetch("garden")
    states = {k: actions.check(world.library.prepare({"repo": "garden", "id": k, "params": {}})).state for k in parts}
    assert states == {"yes": "done", "no": "not-done", "odd": "unknown", "slow": "unknown", "gone": "unknown"}


# The screens, driven through a real pseudo-terminal

class Screenplay:
    """Fork the tool on a terminal, press keys, and read what it shows."""

    def __init__(self, world, *argv, size=(34, 90), env=None):
        self.pid, self.fd = pty.fork()
        if self.pid == 0:  # pragma: no cover - the child
            import fcntl
            import struct
            import termios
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
    play = Screenplay(world).until("Already done, taken off the list: Water the herb bed (herbs: soil is wet)")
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
    play.press("d").until("[h]").press("h").until("on your word?").press("n").until("[h]").press("h")
    play.until("on your word?").press("y").until("Recorded as done.").press(" ").until("q quit").press("q").end()
    assert "not checked" in ending(world)["note"]


def test_skip_until_a_day_and_for_good(world, capsys):
    world.add()
    world.owner.item_revision[7] = 2  # the work item moved on; the owner calls the request stale
    play = Screenplay(world).until("may be out of date").until("q quit").press("\r").until("[s] skip").press("s")
    play.until("Until when?").press("3d\r").until("It comes back on").press(" ").until("Nothing waits for you.")
    play.until("l show 1 for later").press("l").until("back on").until("q quit").press("\r").until("[s] skip").press("s")
    play.until("Until when?").press("never\r").until("Why not?").press("We moved house\r").until("Dropped.").press(" ")
    play.until("q quit").press("q").end()
    assert ending(world) | {"at": 0} == {"state": "not doing it", "note": "We moved house", "at": 0}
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
    play.press("2\r").until("Record this decision: Mint").press("y").until("Recorded.").press(" ").until("q quit")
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
