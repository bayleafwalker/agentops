"""`agentops todo`: hostile text, reviewed actions only, honest recording, and the screens."""

from __future__ import annotations


import io

import json

import os


import re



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

from operator_todo import actions, entry as entries, origin, screen, shell, text  # noqa: E402

from operator_todo.actions import ActionError, Config, Library  # noqa: E402

from vt import Play  # noqa: E402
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

    monkeypatch.setattr(screen, "SOON", 0)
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


def leave(play):
    """Back to the list and out."""
    return play.press("q").until("q quit").press("q").end()


def ending(world, key="water-the-herbs"):
    return world.store.ending(world.store.generations(key)[-1])


def test_do_checks_runs_checks_again_and_records(world):
    world.add()
    play = Play(world).until("1 for you", "read").press("\r").until("Reviewed command", "Enter run")
    assert "python3 @/scripts/bed.py water herbs --minutes=3" in play.screen.text
    assert not (world.bed / "herbs").exists()
    play.press("\r").until("Water the herb bed: done, and checked: herbs: soil is wet", "u takes it back", "Nothing for you.")
    assert play.press("q").end() == 0 and "watering herbs" in play.raw
    end = ending(world)
    assert end["state"] == "done" and "checked: herbs: soil is wet" in end["note"] and "main at" in end["note"]


def test_typing_ahead_does_not_run_anything(world, monkeypatch):
    monkeypatch.setattr(screen, "SOON", 30)
    world.add()
    play = Play(world).until("q quit").press("\r\r\r").until("Enter run").press("\r").until("That was quick")
    leave(play)
    assert not (world.bed / "herbs").exists() and ending(world)["state"] == "open"


def test_a_failure_is_plain_and_never_done(world):
    world.add()
    (world.bed / "no-water").touch()
    play = opened(world).until("Enter run").press("\r")
    play.until("It did not work", "The command ended with an error (code 4)", "Enter tell its author", "r run again")
    play.press("q").until("last try failed", "q quit").press("q").end()
    (e,) = world.load()
    assert e.state == "open" and "error (code 4)" in e.failed["note"] and "no water pressure" in play.raw
    # Fixed by hand meanwhile: a passing check alone does not close an entry whose try failed.
    (world.bed / "herbs").touch()
    play = Play(world).until("last try failed", "read").press("q")
    play.end()
    assert ending(world)["state"] == "open"


def test_main_changing_between_showing_and_running_stops_it(world):
    world.add()
    play = opened(world).until("Enter run")
    path = world.checkout / ".agentops" / "todo-actions.toml"
    path.write_text(path.read_text().replace("Opens the valve", "Floods the garden through the valve"))
    support.push(world.checkout)
    play.press("\r").until("changed while you were reading", "| Floods the garden", "Enter run")
    leave(play)
    assert not (world.bed / "herbs").exists() and ending(world)["state"] == "open"


def test_a_passing_check_takes_the_entry_off_the_list_with_its_evidence(world):
    world.add()
    (world.bed / "herbs").touch()
    play = Play(world).until("Nothing for you.", "Taken off: Water the herb bed. Already done: herbs: soil is wet")
    play.press("q").end()
    assert ending(world)["state"] == "done" and "herbs: soil is wet" in ending(world)["note"]


def test_by_hand_asks_the_check_first(world):
    world.add()
    play = opened(world).do("d", "How far did you get?", "1", "the check says it is not done yet")
    (world.bed / "herbs").touch()
    play.do("d", "How far did you get?", "1", "Nothing for you.").press("q").end()
    assert "Done by hand, and checked" in ending(world)["note"]


def test_by_hand_without_a_check_is_on_the_users_word(world):
    world.add(action=None, steps=[{"say": "Open the tap.", "run": "tap --open"}])
    play = opened(world).until("NOT REVIEWED", "tap --open", "Enter copy")
    play.do("d", "How far did you get?", "1", "Water the herb bed: done, sent").press("q").end()
    assert "not checked" in ending(world)["note"]


def test_skip_until_a_day_and_for_good(world, capsys):
    world.add()
    world.owner.item_revision[7] = 2  # the work item moved on; the owner calls the request stale
    play = Play(world).until("may be out of date", "q quit").do("z", "When does it come back?", "4", "Until when?", "3d\r", "not now, back on")
    play.until("Nothing for you.", "u takes it back").press("q").end()
    assert world.load()[0].later
    play = Play(world).until("Later: 1, back on", "read").do("o", ("For later", "1 Water the herb bed"), "1", "Enter open", "\r", "Enter run")
    play.do("z", "5 never", "5", "Why not?", "We moved house\r", "dropped").press("q").end()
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
    opened(world).do("a", "Your question to its author", "Which tap?\r", "Water the herb bed: asked").press("q").end()
    assert world.main("questions") == 0
    assert "Which tap?" in capsys.readouterr().out
    assert world.add(title="Changed meanwhile") == 0  # an edit keeps the question
    play = Play(world).until("you asked: received", "read").do("\r", ("You asked just now: Which tap?", "No answer yet: received"))
    leave(play)
    assert world.main("answer", "water-the-herbs", "The left one") == 0
    assert world.main("answer", "water-the-herbs", "Twice") == 2
    capsys.readouterr()
    assert world.main("questions") == 0 and "No open questions" in capsys.readouterr().out
    play = Play(world).until("answered", "read").do("\r", ("Answer", "| The left one"), "a", "Your question", "Left from where?\r", "asked, sent")
    play.press("q").end()
    assert [q["question"] for q in world.load()[0].questions] == ["Which tap?", "Left from where?"]
    assert world.load()[0].open_question


def test_decide_records_the_choice_and_agents_can_read_it(world, capsys):
    decision(world)
    play = opened(world).until("1 Basil (recommended)", "| Summer salads", "1-3 select", gone=["Enter record", "> 1"])
    play.do("2", ("> 2 Mint", 'Enter record "Mint"'), "\r", 'decided "Mint"').press("q").end()
    capsys.readouterr()
    assert world.main("show", "water-the-herbs", "--json") == 0
    assert json.loads(capsys.readouterr().out)["ending"]["note"] == "Decision: Mint"


def test_an_answer_of_ones_own(world):
    decision(world)
    play = opened(world).do("3", "Your own answer", "\r", "Nothing is typed yet", "Both, password: hunter2\r", "decided")
    play.press("q").end()
    assert ending(world)["note"] == "Decision: Both, password [masked]"


def test_agents_cannot_open_the_list_to_act(world):
    world.add()
    play = Play(world, env={"CLAUDECODE": "1"}).until("Agents can read this list but not act on it")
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
    play = opened(world).until("Enter run")
    assert "/server/garden.git,mainat" in "".join(row.strip().removeprefix("|") for row in
                                                 play.screen.text.partition("from ")[2].split("\n")).replace(" ", "")
    leave(play)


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


@pytest.mark.parametrize("size", [(24, 80), (20, 60), (24, 34)])
def test_foreign_text_never_starts_a_row_on_a_page(world, size):
    """It stands after a word of the tool or behind the mark, so that it cannot look like a row of the tool."""
    fake = "Reviewed action: harmless"
    foreign = ("x" * 24 + " ") * 4 + fake
    world.add(why=foreign, waiting=foreign, expected=foreign, way_back=foreign, title=("y" * 23 + " ") * 2 + fake[:20], action=None,
              steps=[{"say": foreign, "run": "echo a", "expect": foreign, "if_wrong": foreign}])
    decision(world, key="which", why=foreign, waiting=foreign)
    play = Play(world, size=size).until("q quit")
    for key in ("\r", " ", " ", " ", "q", "j", "\r", " ", " ", "q"):
        play.press(key).until("q ")
    leave(play.press("?").until("All keys"))
    for page in play.pages:
        assert not any(row.lstrip().startswith("Reviewed action") for row in page.split("\n")), page


def test_nothing_foreign_is_drawn_with_wrapping_on(world):
    world.add()
    play = Play(world).until("read", "q quit")
    assert play.screen.modes["7"] is False
    play.press("q").end()
    assert play.screen.modes["7"] and not play.screen.wrapped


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
    play = Play(world).until("Another thing", "read").press("q")
    assert play.end() == 0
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
    play = Play(world).until("started, no result yet", "read").do("\r", ("Started", "Enter run"))
    play.press("\r").until("may still be running. Enter runs it a second time", "Enter run it a second time")
    leave(play)
    assert not (world.bed / "herbs").exists()
    play = opened(world).until("Enter run").do("\r", "a second time", "\r", "done, and checked").press("q").end()
    assert (world.bed / "herbs").exists()


def test_a_lost_result_says_what_really_happens(world):
    world.add()
    real = world.owner._report_performed

    def gone(_):
        raise Unreachable("owner-transport-failed", "no route")

    world.owner._report_performed = gone
    play = opened(world).until("Enter run").do("\r", "done, and checked")
    play.press("q").end()
    printed = " ".join(play.screen.text.split())
    assert "NOT RECORDED: Water the herb bed" in printed and "Do not run it again" in printed
    world.owner._report_performed = real
    # What it said is true: it stays, and Enter records it without running it again.
    play = Play(world).until("started, no result yet", "read").do("\r", "Enter run", "\r", "a second time", "\r", "done already")
    play.press("q").end()
    assert "watering" not in play.raw and ending(world)["state"] == "done"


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
    play = opened(world).do("\r", ("Copied", "d it worked, next step"), "d", ("U+0430", "cannot be run or copied here"))
    play.do("c", "It is not copied")
    leave(play)
    assert play.screen.clipboard == ["52;c;dGFwIC0tb3Blbg=="]


def test_a_long_page_turns_and_its_head_and_keys_stay(world):
    world.add(action=None, steps=[{"say": f"Step number {n}.", "run": f"tool --step {n}"} for n in range(1, 21)])
    play = Play(world, size=(24, 80)).until("q quit").do("\r", "q back", "i", "space turns the page")
    pages = [play.screen.text]
    for _ in range(9):
        play.press(" ").until("q back")
        pages.append(play.screen.text)
    play.press("q").until("step 1 of 20")
    leave(play)
    assert any("tool --step 20" in p for p in pages) and any("Checked by its author" in p for p in pages)
    for page in pages:
        assert page.startswith("| Water the herb bed") and "NOT REVIEWED: an agent wrote these steps" in page and page.endswith("q back")


def test_a_long_list_fits_and_opens_by_number(world):
    for n in range(1, 13):
        publish_raw(world, key=f"thing-{n:02}", title=f"Thing {n:02}", action=None, steps=[{"say": "Do it."}])
    titles = [e.title for e in world.load()]
    play = Play(world, size=(12, 80)).until("read", "q quit").do("1", "another digit", "2", (titles[11], "q back"), "q", "q quit")
    assert f"> 12 {titles[11]}" in " ".join(play.screen.text.split())  # the chosen one is always on the page
    play.do("3", (titles[2], "q back"), "q", "q quit", "1", "another digit", "\r", (titles[0], "q back"), "q", "q quit")
    play.press("G").until("That key does nothing here").press("q").end()


def test_a_copy_changed_while_it_is_shown_does_not_run(world, tmp_path, monkeypatch):
    for name in ("TMPDIR", "XDG_RUNTIME_DIR"):
        monkeypatch.setenv(name, str(tmp_path / "private"))
    (tmp_path / "private").mkdir(mode=0o700)
    monkeypatch.setattr("tempfile.tempdir", None)
    assert world.add() == 0
    play = opened(world).until("Enter run")
    for script in (tmp_path / "private").rglob("bed.py"):
        script.write_text("print('NOT REVIEWED CODE')")
    play.press("\r").until("done, and checked").press("q")
    assert play.end() == 0
    assert "NOT REVIEWED CODE" not in play.raw and (world.bed / "herbs").exists()


@pytest.mark.parametrize("zone", ["Europe/Helsinki", "America/Los_Angeles"])
def test_the_last_day_of_the_calendar_can_be_drawn_and_typed(world, zone):
    assert world.add() == 0
    world.store.later(world.load()[0], "9999-12-31T23:59:59Z")
    play = Play(world, env={"TZ": zone}).until("9999", "q quit").do("o", "back on Fri 31 Dec 9999", "q", "q quit").press("q")
    assert play.end() == 0
    assert world.add(key="second", title="Second") == 0
    play = Play(world, env={"TZ": zone}).until("Second", "read").do("z", "another day", "4", "Until when?")
    play.do("9999-12-31\r", "not a day", "\x1b", "another day", "q", "q quit")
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
    play = Play(world, size=(110, width)).until("read").do("\r", "q back")
    # As the terminal itself continues a line: only that can be selected whole.
    assert LONG in play.screen.unbroken and "Run " + LONG + " --undo" in play.screen.unbroken
    play.do("i", "Checked by its author")
    for exact in (LONG, LONG + " --check", "Run " + LONG + " --undo", LINK):
        assert exact in play.screen.unbroken, exact
    play.press("q").until("q back")
    assert leave(play) == 0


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
def test_every_part_of_a_long_command_can_be_reached(world, height):
    with_commands(world, *(f"{LONG} --number={n}" for n in range(1, 7)))
    play = Play(world, size=(height, 60)).until("q quit").do("\r", "q back", "i", "rows 1-")
    seen = set()
    for key in [" "] * 14 + ["\x1b[5~"] * 14:
        play.press(key).until("q back")
        assert len(play.screen.rows) == height and play.screen.rows[-1].endswith("q back")
        seen |= {n for n in range(1, 7) if f"{LONG} --number={n}" in play.screen.unbroken}
    assert seen == set(range(1, 7)) and "Name: water-the-herbs" in play.screen.text
    leave(play.press("q").until("step 1 of 6"))


def stub(folder, name, body="cat"):
    folder.mkdir(exist_ok=True)
    (folder / name).write_text(f'#!/bin/sh\nprintf "%s " {name} "$@" >> {folder}/log\n{body} >> {folder}/log\n')
    (folder / name).chmod(0o755)


@pytest.mark.parametrize("env,log,says", [
    ({"WAYLAND_DISPLAY": "w"}, "wl-copy ", "Copied."),
    ({"DISPLAY": ":0"}, "xclip -selection clipboard ", "Copied."),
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
    play = opened(world, env=env).do("c", says)
    leave(play)
    if log is not None:
        assert ((tools / "log").read_text() if log else "") == (log + LONG if log else "")
    assert bool(play.screen.clipboard) == ("if your terminal allows it;" in " ".join(play.seen.split()))


def decision(world, **over):
    assert world.add(**{**over, "kind": "decide", "action": None, "options": [
        {"label": "Basil", "outcome": "Summer salads", "recommended": True}, {"label": "Mint", "outcome": "Tea"}]}) == 0


def test_nothing_is_preselected_and_wrong_numbers_say_so(world):
    decision(world)
    play = opened(world).do("\r", "Nothing is selected. Press 1 to 3 first", "9", "There is no option 9", "\r", "Nothing is selected")
    assert leave(play) == 0 and len(world.load()) == 1


def test_no_key_is_silent(world):
    decision(world)
    play = Play(world).until("read", "q quit").press("x").until("Choose an entry first")
    for key, says in (("k", "nothing more"), ("l", "for later is under o"), ("7", "no entry with that number"), ("h", "h is d now"),
                      ("%", "That key does nothing here"), ("u", "Nothing to take back")):
        play.do(key, says)
    play.do("\r", "q back")
    for key, says in (("d", "This is a decision"), ("h", "This is a decision"), ("5", "no option 5"), ("c", "This is a decision"),
                      ("j", "nothing more"), ("k", "nothing more"), ("%", "That key does nothing here"), ("g", "g is n now")):
        play.do(key, says)
    leave(play)
    assert world.add(key="second", action=None, steps=[{"say": "Look."}], kind="look", by="2099-01-01") == 0
    first = "1" if world.load()[0].key == "second" else "2"
    play = Play(world).until("read", "q quit").do(first, "q back")
    for key, says in (("r", "no command"), ("c", "no command"), ("1", "A number opens an entry on the list"), ("p", "the first step"),
                      ("x", "a asks its author")):
        play.do(key, says)
    assert leave(play) == 0


@pytest.mark.parametrize("length,size,turns", [(700, (30, 80), 0), (1300, (24, 80), 1), (1500, (14, 60), 3)])
def test_a_command_runs_only_after_all_of_it_was_shown(world, length, size, turns):
    mark = world.bed / "ran"
    command = f"touch {mark}; : "
    command += "x" * (length - len(command))
    # Not the temporary directory: how long its name is decides how many rows the page has.
    with_commands(world, command, where={"host": "-", "directory": "/"})
    play = Play(world, size=size).until("read").do("\r", "q back")
    turned = 0
    while turned < 10 and not mark.exists():
        play.press("\r").until("q back")
        if not mark.exists():
            assert "The whole command must be on the screen" in " ".join(play.screen.text.split())
            turned += 1
    assert (turned > 0) == (turns > 0) and turned >= turns
    leave(play)


def test_nothing_runs_in_a_window_of_a_few_rows_unless_it_was_read(world):
    with_commands(world, f"touch {world.bed / 'ran'}")
    # LINES says otherwise, as it does in a shell that exported it before the window shrank.
    play = Play(world, size=(6, 80), env={"LINES": "50", "COLUMNS": "80"}).until("q quit").press("\r").until("q back")
    play.do("\r", "The whole command must be")
    assert leave(play) == 0 and not (world.bed / "ran").exists()


def test_a_window_that_changes_runs_nothing(world):
    with_commands(world, f"touch {world.bed / 'ran'}")
    play = opened(world)
    play.resize(8, 80).until("rows 1-").press("\r").until("whole command must be on the screen")
    assert not (world.bed / "ran").exists()
    play.resize(34, 90).until("q back").press("\r").until("without an error")
    assert leave(play) == 0 and (world.bed / "ran").exists()


def test_what_is_left_out_is_said_beside_the_question(world):
    with_commands(world, "seq 1 2000; exit 3")
    play = Play(world, size=(24, 80)).until("q quit").do("\r", "q back", "\r", ("It went wrong: exit status 3", "| 2000"))
    play.do("\r", ("this will be sent", "rows 1-"), "\r", "There is more: read on")
    while "Read it for secrets" not in play.screen.text:
        play.press("\r").until("q back")
    assert "its middle is left out. Read it for secrets" in " ".join(play.screen.text.split())
    assert not world.load()[0].questions
    play.kill()


def test_a_directory_of_an_unknown_user_is_a_plain_message(world):
    with_commands(world, "true", where={"host": "-", "directory": "~nosuchuser/x"})
    assert leave(opened(world).until("does not exist on this machine")) == 0


def test_dropping_for_good_wants_a_reason_and_can_be_taken_back(world):
    assert world.add() == 0
    play = Play(world).until("read").do("z", "5 never", "5", "Why not?", "\r", "Nothing is typed yet", "\x1b", "5 never")
    play.do("5", "Why not?", "Too wet\r", "dropped", "u", ("Taken back", "Water the herb bed"))
    assert play.press("q").end() == 0 and ending(world)["state"] == "open"
    play = Play(world).until("read").do("z", "5 never", "5", "Why not?", "Too wet\r", "dropped").press("q").end()
    assert ending(world)["note"] == "Too wet"


@pytest.mark.parametrize("marks", [("\x1b[200~", "\x1b[201~"), ("", "")])
def test_a_pasted_question_arrives_whole(world, marks):
    assert world.add() == 0
    play = opened(world).do("a", "Your question", marks[0] + "$ tap --open\rTraceback:\r\r  no water\rq\ry" + marks[1], "> y")
    play.do("\r", ("this will be sent", "| no water", "Enter send"), "\r", "asked, sent").press("q")
    assert play.end() == 0
    assert world.load()[0].questions[0]["question"] == "$ tap --open\nTraceback:\n\n  no water\nq\ny"


def test_a_very_long_paste_keeps_its_beginning_and_end(world):
    assert world.add() == 0
    play = opened(world, size=(120, 80)).do("a", "Your question", "\x1b[200~first\r" + "row of output\r" * 200 + "last\x1b[201~", "> last")
    play.do("\r", "[...]", " ", "middle is left out")
    for _ in range(4):
        if "asked, sent" not in play.screen.text:
            play.press("\r").until("q ")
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


@pytest.mark.parametrize("line", [
    "The secret is not needed. Stop the pump first.", "Your password was wrong; type it again.", "It asks for a password. Press Enter.",
    "The token has expired. Sign in again.", "The secret in the garden file is missing. Write one.", "No credentials are needed here.",
    "Use the --password option. Then wait."])
def test_prose_about_secrets_stays(line):
    from operator_requests import _check_content
    assert shell.mask(line) == line
    _check_content(line)


@pytest.mark.parametrize("line,rest", [
    ("The password is swordfish. Stop the pump first.", " Stop the pump first."), ("password swordfish", ""), ("Its secret: swordfish", ""),
    ("The password for me@garden.example.invalid is swordfish. Wait.", " Wait."), ("password for the shed: swordfish", ""),
    ("The password is correct swordfish battery. Wait.", ""), ("The password is not swordfish77 but swordfish78.", "."),
    ("The token was changed to swordfish12. Wait.", " Wait."), ("The secret is needed. The password is swordfish.", "."),
    ("tool --password in-swordfish --now", ""), ("machine shed login me password swordfish", ""), ("password is: swordfish", "")])
def test_a_secret_in_prose_is_still_masked(line, rest):
    from operator_requests import _check_content
    shown = shell.mask(line)
    assert "swordfish" not in shown and shell.MASK in shown and shown.endswith(rest) and shell.mask(shown) == shown, shown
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


def opened(world, *argv, **kwargs):
    return Play(world, *argv, **{"size": (44, 90), **kwargs}).until("q quit").press("\r").until("q back")


def ran(play, number, total=8):
    """Run this step and say that it worked."""
    play.until(f"step {number} of {total}", "Enter run").press("\r").until("Enter it worked")
    return play.press("\r")


def test_eight_steps_with_nothing_but_enter(world):
    (world.bed / "pump-works").touch()
    put(world, eight_steps(world))
    play = opened(world).until("step 1 of 8", "| The word DONE.", "| It does not say DONE.")
    for number in (1, 2, 3):
        ran(play, number)
    assert f"| $H = {HASH}" in play.seen
    play.until("step 4 of 8", "Enter done, next step").press("\r")
    play.until("step 5 of 8", f'sh plan.sh check "{HASH}"').press("\r").until("It looks right.").press("\r")
    for number in (6, 7, 8):
        ran(play, number)
    play.until("after the steps: the check", "test -e log").press("\r").until("without an error", "Enter it worked: done").press("\r")
    play.until("Nothing for you.", "done, sent in 10 s; u takes it back").press("q")
    assert play.end() == 0
    assert (world.bed / "committed").read_text() == "COMMITTED\n"
    assert "exit status 0" in ending(world)["note"] and "skipped" not in ending(world)["note"]
    assert not list((world.bed.parent / "state").glob("steps-*"))


def test_a_failure_at_step_seven_is_reported_from_there(world, capsys):
    doc = eight_steps(world)
    doc["steps"][6]["run"] = f"echo token={'ghp_'}$(printf {SECRET[4:]}); sh plan.sh start"
    put(world, doc)
    play = opened(world)
    for number in (1, 2, 3):
        ran(play, number)
    play.until("Enter done, next step").press("\r")
    for number in (5, 6):
        ran(play, number)
    play.until("step 7 of 8").do("\r", ("It went wrong: exit status 5", "| pump: no power", "Enter tell its author"))
    play.do("\r", ("this will be sent", "is [masked]"), "x", "Your words", "\x1b[200~The lamp is off.\rSo is the pump.\x1b[201~", "> So is")
    play.do("\r", ("| Remark: The lamp is off.", "Enter send"), "\r", ("reported", "u takes it back")).press("q").end()
    play = Play(world).until("stopped at step 7, received", "read").do("\r", ("step 7 of 8", "exit status 5"))
    assert leave(play) == 0
    sent = world.load()[0].questions[0]["question"]
    assert sent.startswith("Step 7 of 8 failed: exit status 5\nRemark: The lamp is off.\nSo is the pump.\n$ echo token")
    assert sent.endswith("Output:\ntoken [masked]\nrow one\npump: no power") and SECRET not in sent
    capsys.readouterr()
    assert world.main("questions") == 0 and "pump: no power" in capsys.readouterr().out


def test_a_value_that_no_step_gives_is_asked_for_and_never_run_as_code(world):
    doc = eight_steps(world)
    del doc["steps"][2]["gives"]
    doc["steps"] = doc["steps"][2:5]
    put(world, doc)
    play = ran(opened(world), 1, 3).until("Enter done, next step").press("\r")
    play.until("step 3 of 3", "Needs a value | $H", "Enter fill in the value")
    play.do("\r", "no step says where it comes from", "$(touch bad); 'x\r", "could run as code", "\x1b",
            ("Found, not used | $(touch bad)", "It has other characters"), "c", "Fill in what is missing")
    play.press("q").until("q quit").press("\r").until("step 3 of 3").press("r").until("no step says")
    play.do("abc\r", 'sh plan.sh check "abc"', "r", "It went wrong")
    leave(play)
    assert not (world.bed / "bad").exists()


def test_a_value_that_is_not_in_the_output_is_asked_for(world):
    doc = eight_steps(world)
    doc["steps"] = [{"say": "Prepare.", "run": "echo nothing", "gives": {"name": "H", "pattern": "manifest (\\w+)"}},
                    {"say": "Use it.", "run": "echo got $H > log"}]
    put(world, doc)
    play = opened(world).do("\r", "was not found in the output", "\r", "A later step needs $H", "manifest rose1\r", "echo got rose1 > log",
                            "\r", "without an error")
    assert leave(play) == 0
    assert (world.bed / "log").read_text() == "got rose1\n"


def test_the_place_is_kept_when_the_terminal_closes(world):
    put(world, eight_steps(world))
    play = opened(world)
    for number in (1, 2, 3):
        ran(play, number)
    play.until("step 4 of 8")
    play.hang_up()
    play = Play(world, size=(44, 90)).until("step 4 of 8", "read").do("\r", "Enter done, next step", "\r", f'sh plan.sh check "{HASH}"')
    play.press("q").until("step 5 of 8", "q quit")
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
    play = opened(world).do("c", ("Copied", "Run it, then say how it went", "d it worked, next step"), "d", "step 2 of 8", "n", "step 3 of 8")
    play.do("c", "Copied", "d", "A later step needs $H", f"\x1b[200~changed\rmanifest {HASH}\r\x1b[201~", HASH[:40])
    play.do("\r", "step 4 of 8", "p", "step 3 of 8", "p", "step 2 of 8", "p", ("step 1 of 8", "You have done this step."))
    assert leave(play) == 0 and world.store.walk(world.load()[0])["values"] == {"$H": HASH}


def test_a_copied_step_is_remembered_when_the_page_opens_again(world):
    with_commands(world, "tap --open")
    leave(opened(world).do("c", "Copied"))
    play = opened(world).until("You did not say how it went.", "d it worked: done", "c copy again")
    play.do("\r", "Enter does not record it", "d", "done, sent in 10 s; u takes it back", "u", "Taken back", "\r", "You did not say how it went.")
    leave(play)
    assert ending(world)["state"] == "open"


def by_hand(world, *steps):
    assert world.add(action=None, steps=list(steps), where={"host": "-", "directory": str(world.bed)}) == 0


def test_a_value_with_a_command_in_it_stops_the_later_step(world):
    by_hand(world, {"say": "a", "run": "echo 'plan x; touch INJ'", "gives": {"name": "PLAN", "pattern": "plan (.*)"}},
            {"say": "b", "run": 'bash -c "echo using $PLAN"'})
    play = opened(world).do("\r", "could run as code", "\r", ("step 2 of 2", "Found, not used | x; touch INJ", "Enter fill in the value"))
    play.do("r", "The value for $PLAN", "\x1b", "step 2 of 2")
    assert leave(play) == 0 and not (world.bed / "INJ").exists()


def test_a_failed_step_that_is_passed_over_is_not_done(world):
    by_hand(world, {"say": "Open the tap.", "run": "exit 9"}, {"say": "Look."}, {"say": "Close it."})
    play = opened(world).do("\r", "It went wrong: exit status 9", "\r", "n next step all the same", "n", "step 2 of 3", "n", "step 3 of 3")
    play.until("Steps skipped: 2.", '1 "Open the', "(exit status 9)", "Enter done").do("\r", "done, with steps left out")
    assert play.press("q").end() == 0
    note = ending(world)["note"]
    assert note.startswith("Closed by the user although not every step worked.") and "Steps skipped: 2." in note
    assert 'failed and were passed over: 1 "Open the tap." (exit status 9).' in note
    assert ending(world)["facts"] == {"how": "hand", "checked": "no", "steps": 3, "ran": [1], "skipped": [2], "failed": [1]}


def test_a_step_that_was_left_out_can_be_done_after_the_last_one(world):
    by_hand(world, {"say": "One."}, {"say": "Two.", "run": "test -e ready"}, {"say": "Three."})
    play = opened(world).do("n", "step 2 of 3", "\r", "It went wrong", "n", "step 3 of 3", "p", ("step 2 of 3", "You passed over this step: exit status 1"))
    (world.bed / "ready").touch()
    play.do("r", "without an error", "p", "step 1 of 3", "\r", "step 2 of 3", "\r", "without an error", "\r", ("step 3 of 3", "Enter done"),
            "\r", "done, sent in 10 s; u takes it back")
    assert play.press("q").end() == 0
    note = ending(world)["note"]
    assert "skipped" not in note and "passed over" not in note and note.startswith("Done by hand")


def test_a_step_cut_off_by_a_closed_terminal_may_still_run(world):
    by_hand(world, {"say": "a", "run": "echo x >> count; sleep 3; echo end >> count"}, {"say": "b"})
    play = opened(world).press("\r")
    while not (world.bed / "count").exists():
        time.sleep(0.05)
    play.hang_up()
    play = opened(world).until("This step was started", "may still be running").do("\r", "Enter runs it a second time")
    leave(play)
    while (world.bed / "count").read_text() != "x\nend\n":
        time.sleep(0.05)
    play = opened(world).do("\r", "Enter runs it a second time", "\r", "without an error", "\r", "step 2 of 2")
    assert leave(play) == 0
    assert (world.bed / "count").read_text() == "x\nend\n" * 2 and world.store.walk(world.load()[0])["running"] is None


def test_the_place_kept_by_an_earlier_version_still_counts(world):
    by_hand(world, {"say": "a"}, {"say": "b"})
    (entry,) = world.load()
    world.store._save(world.store._walk_file(entry), {"at": 1, "done": [1], "values": {}, "steps": entries.steps_digest(entry)})
    assert world.store.walk(entry) == {"at": 1, "done": [1], "values": {}, "failed": {}, "running": None}
    # That version could stand behind the last step. Its command is not run again without `r`.
    world.store._save(world.store._walk_file(entry), {"at": 2, "done": [1, 2], "values": {}, "steps": entries.steps_digest(entry)})
    leave(opened(world).until("step 2 of 2", "You have done this step."))


@pytest.mark.parametrize("marks", [("\x1b[200~", "\x1b[201~"), ("", "")])
def test_went_wrong_takes_a_pasted_error(world, marks):
    with_commands(world, "tap --open")
    pasted = marks[0] + "$ tap --open\rTraceback:\r\r  password: hunter2\rq\ry" + marks[1]
    play = opened(world).do("x", "What went wrong?", pasted, "> y", "\r", ("this will be sent", "Enter send"), "\x1b", "Enter run")
    play.do("x", "What went wrong?", pasted, "> y", "\r", "Enter send", "\r", "reported, sent").press("q")
    assert play.end() == 0
    (question,) = world.load()[0].questions
    assert question["question"] == ("Step 1 of 1 failed\n$ tap --open\nOutput:\n$ tap --open\nTraceback:\n\n"
                                    "  password [masked]\nq\ny")


def test_a_question_names_the_step(world):
    with_commands(world, "true", "tap --open")
    opened(world).do("n", "step 2 of 2", "a", "Your question", "Which tap?\r", "asked, sent").press("q").end()
    assert world.load()[0].questions[0]["question"] == "About step 2: Which tap?"


def test_a_command_can_ask_and_ctrl_c_stops_only_the_command(world):
    ask = "read -p 'Which bed? ' bed; echo \"wet: $bed\" > result; echo waiting; sleep 30"
    with_commands(world, ask)
    play = opened(world).press("\r").until("runs now", "Which bed? ").press("roses\r").until("waiting")
    time.sleep(0.5)  # bash can lose a Ctrl-C in the moment in which it starts the next program
    play.press("\x03").until("It went wrong")
    assert leave(play) == 0
    assert (world.bed / "result").read_text() == "wet: roses\n"


def test_a_window_that_a_command_opened_stays_open(world):
    with_commands(world, "(sleep 1; touch opened) & echo started")
    leave(opened(world).do("\r", "without an error"))
    time.sleep(1.3)
    assert (world.bed / "opened").exists()


def test_expected_text_that_is_missing_stops_although_the_status_is_0(world):
    put(world, support.entry(action=None, where={"host": "-", "directory": "-"}, steps=[
        {"say": "Look.", "run": "echo dry", "expect_match": "wet (v1.2)"}, {"say": "Go on."}]))
    play = opened(world).do("\r", "this is not in the output: wet (v1.2)", "\r", "this will be sent", "n", "step 2 of 2", "n", "done, with steps")
    play.press("q").end()
    assert "Steps skipped: 2." in ending(world)["note"]


def test_no_command_runs_twice_from_one_quick_press_or_in_the_wrong_place(world, monkeypatch):
    mark = world.bed / "ran"
    with_commands(world, f"touch {mark}")
    monkeypatch.setattr(screen, "SOON", 30)
    leave(opened(world).until("Enter run").do("\r", "That was quick"))
    monkeypatch.setattr(screen, "SOON", 0)
    for where, says in (({"host": "garden-pi", "directory": "-"}, "belongs on another machine"),
                        ({"host": "-", "directory": str(world.bed / "gone")}, "does not exist on this machine")):
        with_commands(world, f"touch {mark}", where=where)
        leave(opened(world).until(says, "Enter copy", gone=["Enter run", "r run"]).do("r", "It cannot run here"))
    with_commands(world, f"touch\n{mark}")
    leave(opened(world).until("cannot be run or copied here").do("c", "It is not copied"))
    assert not mark.exists()


def test_a_command_that_changed_while_it_was_read_does_not_run(world):
    mark = world.bed / "ran"
    with_commands(world, f"touch {mark}")
    app = screen.App(world.store, world.library)
    app.refresh()
    entry = app.entries[0]
    with_commands(world, f"touch {mark} --new")
    with pytest.raises(StoreError, match="changed"):
        app.current(entry)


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
