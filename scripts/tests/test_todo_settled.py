"""`agentops todo` noticing by itself that an entry is settled, with stand-in sources."""
from __future__ import annotations

import json
import os
import socket
import sys
from datetime import timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import todo_support as support  # noqa: E402
from operator_todo import entry as entries, screen, settled, text  # noqa: E402, F401
from operator_todo.store import StoreError, Unreachable  # noqa: E402, F401
from test_todo import Screenplay, ending, world  # noqa: E402, F401

HERE = socket.gethostname()
BY_HAND = {"action": None, "steps": [{"say": "Do it."}]}


class StandIn(settled.Sources):
    """Files are real; everything behind a network is what the test says."""

    def __init__(self, library=None, *, forge=None, items=None, tools=None):
        super().__init__(library, 1)
        self.answers, self.items, self.tools = forge or {}, items or {}, tools or {}

    def forge(self, repo, path):
        found = self.answers[f"{repo}/{path.partition('?')[0]}"]
        if isinstance(found, Exception):
            raise found
        return found

    def item(self, number):
        return self.items[number]

    def installed(self, name):
        return self.tools.get(name)


def pull(state="open", merged=False, number=5):
    return {"github:garden/tools/pulls/5": {"number": number, "state": state, "merged": merged}}


def releases(*tags, **over):
    return {"github:garden/tools/releases": [{"tag_name": t, "draft": False, "prerelease": False, **over} for t in tags]}


PULL = {"pull_request": "github:garden/tools#5"}
PROVEN = {**PULL, "proves": "Merging it opens the valve."}
RELEASE = {"release": "github:garden/tools", "at_least": "1.2.0"}
TOOL = {"installed": "gardenctl", "at_least": "1.2", "host": HERE}


def state(condition, **sources):
    e = entries.from_input(support.entry(done_when=condition, **BY_HAND))
    return settled.ask(e, StandIn(**sources)).state


# The conditions

@pytest.mark.parametrize("bad", [
    "rm -rf ~", {}, [], {"run": "true"}, {"file": "status.json", "host": "a"}, {"file": "~/x"}, {"file": "~/x", "host": "a", "json": "/a"},
    {"file": "~/x", "host": "a", "run": "id"}, {"pull_request": "garden/tools#5"}, {"pull_request": "github:garden/../x#5"},
    {"pull_request": "github:garden/tools#5", "is": "open"}, {"release": "github:garden/tools", "at_least": "1.2.0rc1"},
    {"installed": "../x", "at_least": "1", "host": "a"}, {"item_closed": True}, {"item_closed": "12"}, {"action_check": True},
    {"cannot_check": " "}, {"cannot_check": "<why no program can tell>"}, [PULL, {"cannot_check": "x"}], [PULL] * 5,
])
def test_only_the_fixed_forms_are_accepted(bad):
    with pytest.raises(entries.EntryError) as caught:
        entries.from_input(support.entry(done_when=bad, **BY_HAND))
    assert any("`done_when`" in p and '"item_closed": 12' in p for p in caught.value.problems)


def test_new_entries_need_both_answers_and_stored_ones_do_not(world, capsys):  # noqa: F811
    assert world.add(done_when=None, no_routine=None) == 2
    said = capsys.readouterr().err
    assert "`done_when` is missing" in said and "`no_routine` is missing" in said
    world.add()
    (snapshot,) = world.owner.requests.values()
    do = snapshot["packet"]["procedure"]["steps"][0]
    do["partial_progress"] = json.dumps({k: v for k, v in json.loads(do["partial_progress"]).items()
                                         if k not in ("done_when", "no_routine")})
    (old,) = world.load()
    assert old.done_when == [] and old.no_routine == "" and entries.as_json(old)["done_when"] is None


@pytest.mark.parametrize("condition, sources, expected", [
    (PULL, {"forge": pull()}, "open"),
    (PULL, {"forge": pull("closed", True)}, "settled"),
    (PULL, {"forge": pull("closed")}, "odd"),
    ({**PULL, "is": "closed"}, {"forge": pull("closed")}, "settled"),
    (PULL, {"forge": pull("closed", True, number=6)}, "unknown"),
    (PULL, {"forge": {"github:garden/tools/pulls/5": {"message": "moved"}}}, "unknown"),
    (PULL, {"forge": {"github:garden/tools/pulls/5": SystemExit("no login")}}, "unknown"),
    (RELEASE, {"forge": releases("v1.1.9", "v1.10.0")}, "settled"),
    (RELEASE, {"forge": releases("v1.1.9")}, "open"),
    (RELEASE, {"forge": releases()}, "open"),
    (RELEASE, {"forge": releases("v1.2.0", draft=True)}, "open"),
    (RELEASE, {"forge": releases("v1.2.0", prerelease=True)}, "open"),
    (RELEASE, {"forge": releases("v1.2.0-rc1", "seeds-v9.0.0")}, "open"),
    ({**RELEASE, "tag_prefix": "seeds-v"}, {"forge": releases("seeds-v9.0.0")}, "settled"),
    (TOOL, {"tools": {"gardenctl": "1.2.0"}}, "settled"),
    (TOOL, {"tools": {"gardenctl": "1.1.9"}}, "open"),
    (TOOL, {"tools": {"gardenctl": "1.2.0rc1"}}, "unknown"),
    (TOOL, {}, "open"),
    ({**TOOL, "host": "garden-pi"}, {"tools": {"gardenctl": "1.2.0"}}, "unknown"),
    ({"item_closed": 12}, {"items": {12: "done"}}, "settled"),
    ({"item_closed": 12}, {"items": {12: "active"}}, "open"),
    ({"item_closed": 12}, {}, "unknown"),
    ([PULL, TOOL], {"forge": pull("closed", True), "tools": {"gardenctl": "1.1"}}, "open"),
    ([PULL, TOOL], {"forge": pull("closed", True), "tools": {"gardenctl": "1.2"}}, "settled"),
    ([PULL, TOOL], {"tools": {"gardenctl": "1.2"}}, "unknown"),
])
def test_what_each_source_means(condition, sources, expected):
    assert state(condition, **sources) == expected


def test_a_value_in_a_file(tmp_path):
    path = tmp_path / "status.json"
    condition = {"file": str(path), "host": HERE, "json": "/disks/0/warned", "equals": True}
    assert state(condition) == "open" and state({"file": str(path), "host": HERE}) == "open"
    for content, expected in (('{"disks": [{"warned": true}]}', "settled"), ('{"disks": [{"warned": false}]}', "open"),
                              ('{"disks": [{"warned": 1}]}', "open"), ('{"disks": []}', "unknown"), ("{", "unknown"),
                              ('{"a": "' + "x" * settled.MOST_BYTES + '"}', "unknown")):
        path.write_text(content)
        assert state(condition) == expected, content[:40]
    assert state({"file": str(path), "host": HERE}) == "settled"
    path.unlink()
    os.mkfifo(path)  # nobody writes to it
    assert state(condition) == "unknown"


def test_a_source_that_hangs_is_unknown(monkeypatch):
    import time
    monkeypatch.setattr(StandIn, "item", lambda *_: time.sleep(20))
    e = entries.from_input(support.entry(done_when={"item_closed": 12}, **BY_HAND))
    sources = StandIn()
    sources.seconds = -4.8  # leaves 0.2 seconds
    assert settled.ask(e, sources).state == "unknown"


# The sweep

def merged(world, **over):  # noqa: F811
    assert world.add(done_when=PROVEN, **{**BY_HAND, **over}) == 0
    return StandIn(world.library, forge=pull("closed", True))


@pytest.fixture(autouse=True)
def quiet_add(monkeypatch):
    """`add` asks the sources too; here nothing is settled at that moment."""
    monkeypatch.setattr(settled, "Sources", lambda library=None, seconds=1: StandIn(library, forge=pull()))


def test_settled_leaves_the_list_with_its_evidence_and_can_come_back(world, capsys):  # noqa: F811
    sources = merged(world)
    assert settled.sweep(world.store, sources, record=False)[0][0] == "settled" and len(world.load()) == 1
    assert [what for what, *_ in settled.sweep(world.store, sources)] == ["settled"]
    assert world.load() == [] and ending(world)["note"].startswith(settled.MARK + "pull request github:garden/tools#5")
    capsys.readouterr()
    assert world.main("--settled") == 0 and "is merged" in capsys.readouterr().out
    play = Screenplay(world).until("Nothing waits for you.").until("q quit").press("u").until("| 1. Water the herb bed")
    play.until("bring it back").press("1").until("Put it back").press("y").until("It is back on the list.").until("q quit")
    play.press("q").end()
    (back,) = world.load()
    assert back.kept and "brought it back" in back.again
    rows = settled.sweep(world.store, sources)
    assert [what for what, *_ in rows] == ["marked"] and len(world.load()) == 1
    assert world.store.recently_settled() == []


def test_what_the_user_closed_is_not_shown_as_settled_by_itself(world):  # noqa: F811
    world.add(**BY_HAND)
    world.store.done(world.load()[0], "Done by hand.", by_user=True)
    assert world.store.recently_settled() == []


@pytest.mark.parametrize("case", ["decide", "look", "failed", "started", "asked", "walking"])
def test_what_needs_the_user_is_only_marked(world, case):  # noqa: F811
    options = [{"label": "Basil", "outcome": "x", "recommended": True}, {"label": "Mint", "outcome": "y"}]
    sources = merged(world, **({"kind": "decide", "options": options, "steps": None} if case == "decide" else
                               {"kind": "look"} if case == "look" else {}))
    (e,) = world.load()
    if case in ("failed", "started"):
        world.store.start(e)
    if case == "failed":
        world.store.failed(e, "No water.")
    if case == "walking":
        world.store.save_walk(e, {"at": 1, "done": [0], "values": {}})
    if case == "asked":
        world.store.ask(e, "Which tap?")
    assert [what for what, *_ in settled.sweep(world.store, sources)] == ["marked"]
    (e,) = world.load()
    assert e.doubt["reason"].startswith("Probably no longer needed: pull request")
    assert e.open_question if case == "asked" else e.failed if case == "failed" else True
    assert "Look again before you start" in screen.entry_lines(e, 80)
    revision = e.revision
    assert settled.sweep(world.store, sources) == [] and world.load()[0].revision == revision  # said once


def test_a_source_that_is_down_settles_nothing_and_keeps_a_mark(world):  # noqa: F811
    sources = merged(world, kind="look")
    settled.sweep(world.store, sources)
    sources.answers = {"github:garden/tools/pulls/5": OSError("no route")}
    assert [what for what, *_ in settled.sweep(world.store, sources)] == ["unknown"]
    assert world.load()[0].doubt
    sources.answers = pull()  # opened again: the mark was wrong
    assert [what for what, *_ in settled.sweep(world.store, sources)] == ["cleared"]
    assert world.load()[0].doubt is None


def test_a_closed_pull_request_or_work_item_is_a_reason_to_look_not_proof(world):  # noqa: F811
    world.add(done_when=PULL, items=[7, 12], **BY_HAND)
    odd = StandIn(world.library, forge=pull("closed"), items={12: "active"})
    assert settled.judge(world.load()[0], odd).doubt.endswith("was closed without a merge.")
    closed = StandIn(world.library, forge=pull(), items={12: "done"})
    verdict = settled.judge(world.load()[0], closed)
    assert "work item 12 is closed" in verdict.doubt and not verdict.settled  # 7 is the catch-all item of the settings
    assert not settled.judge(world.load()[0], StandIn(world.library, forge=pull(), items={12: "active"})).doubt


def test_an_unconfirmed_entry_is_marked_after_its_days(world, monkeypatch):  # noqa: F811
    world.add(fresh_days=3, **BY_HAND)
    sources = StandIn(world.library)
    assert settled.sweep(world.store, sources) == []
    real = text.now
    monkeypatch.setattr(text, "now", lambda: real() + timedelta(days=4))
    assert settled.sweep(world.store, sources)[0][2].startswith("Perhaps out of date: its author has not confirmed it since")
    monkeypatch.setattr(text, "now", real)
    world.add(fresh_days=3, **BY_HAND)  # the author confirms it
    assert world.load()[0].doubt is None


def test_a_mark_does_not_end_the_wait_that_the_user_chose(world):  # noqa: F811
    sources = merged(world, kind="look")
    world.store.later(world.load()[0], text.stamp(world.owner.now() + timedelta(days=3)))
    settled.sweep(world.store, sources)
    assert world.load()[0].later


def test_the_check_of_a_reviewed_action_counts(world):  # noqa: F811
    world.add()
    sources = StandIn(world.library)
    world.load()[0].done_when = []
    e = world.load()[0]
    e.done_when = []
    assert settled.ask(e, sources).state == "open"
    (world.bed / "herbs").touch()
    assert settled.judge(e, sources).settled.startswith("Opens the valve of one plant bed")
    assert "herbs: soil is wet (garden, main at" in settled.judge(e, sources).settled


def test_one_change_in_between_is_left_alone(world):  # noqa: F811
    sources = merged(world)
    load = world.store.load

    def late():
        found = load()
        world.store.load = load
        world.owner.requests[found.entries[0].request_id]["revision"] += 1
        return found

    world.store.load = late
    assert settled.sweep(world.store, sources) == [] and len(world.load()) == 1


def test_add_refuses_what_is_settled_and_warns_about_steps(world, capsys, monkeypatch):  # noqa: F811
    assert world.add(where={"host": "-", "directory": str(world.bed)}, action=None,
                     steps=[{"say": "Go.", "run": "no-such-tool --now"}]) == 0
    said = capsys.readouterr().out
    assert "The program no-such-tool is not here." in said
    monkeypatch.setattr(settled, "Sources", lambda *_: StandIn(forge=pull("closed", True)))
    assert world.add(key="another-one", done_when=PULL, **BY_HAND) == 2
    assert "already settled" in capsys.readouterr().err


def test_steps_begun_during_the_sweep_keep_the_entry(world):  # noqa: F811
    merged(world)
    (e,) = world.load()
    world.store.save_walk(e, {"at": 1, "done": [0], "values": {}})
    with pytest.raises(StoreError, match="in the middle"):
        world.store.settle(e, "x")
    assert len(world.load()) == 1


def test_a_value_that_an_earlier_step_gives_is_not_missing(tmp_path):
    steps = [{"say": "Look.", "run": "echo bed-7", "gives": {"name": "BED_ID", "pattern": "bed-[0-9]+"}},
             {"say": "Water.", "run": "echo $BED_ID $NO_SUCH_VALUE <minutes>"}]
    doc = support.entry(action=None, where={"host": "-", "directory": str(tmp_path)}, steps=steps)
    assert settled._missing(entries.from_input(doc)) == ["The variable NO_SUCH_VALUE has no value here."]


# One rule for the sweep, for opening the list and for reading it again

BEGUN = {  # back at the first step, or still in it
    "first step may still run": {"running": {"step": 1, "at": "2026-05-01T09:00:00Z"}},
    "back after two steps": {"done": [1, 2]}, "back after it failed": {"failed": {"1": "exit status 9"}}}


@pytest.mark.parametrize("case, leaves", [
    ("hands", True), ("sign-in", True), ("sign", False), ("look", False), ("asked", False), ("last step", False),
    *((case, False) for case in BEGUN), ("cannot_check", False), ("brought back", False), ("failed", False), ("started", False), ("blank", False)])
@pytest.mark.parametrize("way", ["sweep", "opening", "r"])
def test_a_passing_action_check_means_the_same_everywhere(world, case, leaves, way):  # noqa: F811
    over = {"kind": case} if case in ("hands", "sign-in", "sign", "look") else {}
    if case == "last step" or case in BEGUN:
        over = {"steps": [{"say": "Open the tap."}, {"say": "Close it."}]}
    if case == "cannot_check":
        over = {"done_when": {"cannot_check": "Only the user can smell it."}}
    world.add(**over)
    (e,) = world.load()
    if case == "asked":
        world.store.ask(e, "Which tap?")
    if case == "last step":
        world.store.save_walk(e, {"at": 1, "done": [0], "values": {}})
    app = screen.App(world.store, world.library)
    if way == "r":  # the list was open before the steps were begun
        app.refresh()
    if case in BEGUN:
        world.store.save_walk(e, {"at": 0, "done": [], "values": {}, **BEGUN[case]})
        with pytest.raises(StoreError, match="in the middle"):  # also if it began after the list was read
            world.store.settle(e, "x")
    if case in ("failed", "started"):
        world.store.start(e)
    if case == "failed":
        world.store.failed(e, "No water.")
    if case == "blank":
        next(iter(world.owner.requests.values()))["packet"]["reason"] = "<why only the user can do this>"
    if case == "brought back":
        world.store.settle(e, "x")
        world.store.bring_back(world.store.recently_settled()[0][0])
    (world.bed / "herbs").touch()
    if way == "sweep":
        settled.sweep(world.store, StandIn(world.library))
    else:
        app.refresh()
        assert [x.key for x in app.entries] == ([] if leaves else ["water-the-herbs"])
        assert len(app.news) == leaves
    found = world.load()
    assert len(found) == (not leaves)
    if not leaves and case != "cannot_check":
        shown = app.entries[0] if way != "sweep" else found[0]
        assert shown.doubt["reason"].startswith("Probably no longer needed: the check of its reviewed action")


@pytest.mark.parametrize("kind", ["hands", "sign-in"])
@pytest.mark.parametrize("condition, leaves", [
    (PULL, False), ({"item_closed": 12}, False), ([PULL, {"item_closed": 12}], False), (PROVEN, True),
    ({"item_closed": 12, "proves": "It is closed by the sensor."}, True), (RELEASE, True), (TOOL, True),
    ({"file": "/etc", "host": HERE}, True), ([PULL, TOOL], True)])
def test_other_work_that_is_finished_is_not_proof_without_a_reason(world, kind, condition, leaves):  # noqa: F811
    e = entries.from_input(support.entry(done_when=condition, kind=kind, **BY_HAND))
    sources = StandIn(world.library, forge={**pull("closed", True), **releases("v1.2.0")}, items={12: "done"},
                      tools={"gardenctl": "1.2.0"})
    verdict = settled.judge(e, sources)
    assert bool(verdict.settled) == leaves and bool(verdict.doubt) != leaves


def test_a_stored_entry_with_blanks_stays_readable_and_says_so(world, capsys):  # noqa: F811
    world.add(action=None, steps=[{"say": "Open the tap."}])
    (snapshot,) = world.owner.requests.values()
    snapshot["packet"]["reason"] = "<why only the user can do this>"
    do = snapshot["packet"]["procedure"]["steps"][0]
    do["partial_progress"] = json.dumps({**json.loads(do["partial_progress"]), "done_when": [{"cannot_check": "<why>"}]})
    app = screen.App(world.store, world.library)
    app.refresh()
    assert app.unreadable == [] and app.entries[0].blanks == ["why"] and screen.badge(app.entries[0]) == "incomplete"
    assert "Incomplete: its author left this blank: why" in screen.entry_lines(app.entries[0], 80)
    assert world.add(why="<why only the user can do this>") == 2  # a new one is still refused


# Opening an entry

@pytest.mark.parametrize("answer", ["y", "n"])
def test_opening_a_settled_entry_says_so_first(world, monkeypatch, answer):  # noqa: F811
    merged(world)
    monkeypatch.setattr(settled, "Sources", lambda *_: StandIn(world.library, forge=pull("closed", True)))
    play = Screenplay(world).until("q quit").press("\r").until("This is settled already:").until("| pull request")
    play.until("Take it off the list?").press(answer)
    play.until("Nothing waits for you." if answer == "y" else "[h] done by hand").until("q quit" if answer == "y" else "[q] back")
    play.press("q" if answer == "y" else "qq").end()
    assert ending(world)["state"] == ("done" if answer == "y" else "open")


def test_missing_things_are_shown_above_the_steps(world):  # noqa: F811
    world.add(where={"host": "-", "directory": "-"}, action=None, steps=[{"say": "Go.", "run": "no-such-tool"}])
    play = Screenplay(world).until("q quit").press("\r").until("Its steps may not work here").until("| The program no-such-tool is not here.")
    play.until("[q] back").press("qq").end()


@pytest.mark.parametrize("command, says", [
    ("ls -l | sort && echo done", []), ("FOO=1; echo $FOO", []), ("echo '$NOT_ASKED'", []), ("echo ${HOME}/x", []),
    ("if no-such-tool; then x; fi", []), ("mkdir new && cd new && ./tool", []), ("sudo -u x no-such-tool", []),
    ("cd gone && ls", ["The folder gone is not here."]), ("ls | no-such-tool", ["The program no-such-tool is not here."]),
    ("./no-such-script", ["The program ./no-such-script is not here."]), ("echo 'open", []),
    ("echo $NO_SUCH_VALUE", ["The variable NO_SUCH_VALUE has no value here."]),
])
def test_the_dry_check_is_quiet_where_it_is_not_sure(tmp_path, command, says):
    where = {"host": "-", "directory": str(tmp_path)}
    e = entries.from_input(support.entry(action=None, where=where, steps=[{"say": "Go.", "run": command}]))
    assert settled.dry_check(e) == says
    e.where["host"] = "another-machine"
    assert settled.dry_check(e) == []


# The timer and the command

def test_the_timer_is_installed_and_removed_without_a_trace(tmp_path, monkeypatch):
    log = tmp_path / "log"
    stub = tmp_path / "bin" / "systemctl"
    stub.parent.mkdir()
    stub.write_text(f"#!/bin/sh\necho \"$@\" >> {log}\n")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{stub.parent}:{os.environ['PATH']}")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    program = Path("/srv/garden/agentops/bin/agentops")
    assert "timer remove" in settled.TIMER.act("install", program)[1]
    units = sorted(p.name for p in (tmp_path / "config" / "systemd" / "user").iterdir())
    assert units == [f"{settled.TIMER.unit}.service", f"{settled.TIMER.unit}.timer"]
    assert f'"{program}" todo sweep' in (tmp_path / "config" / "systemd" / "user" / units[0]).read_text()
    settled.TIMER.act("remove", program)
    assert list((tmp_path / "config" / "systemd" / "user").iterdir()) == []
    assert "enable --now" in log.read_text() and "disable --now" in log.read_text()
    with pytest.raises(OSError, match="worktree"):
        settled.TIMER.act("install", Path("/srv/agentops.worktrees/x/bin/agentops"))


def test_the_sweep_command_tells_and_fails_honestly(world, capsys, monkeypatch):  # noqa: F811
    merged(world)
    monkeypatch.setattr(settled, "Sources", lambda *_: StandIn(world.library, forge=pull("closed", True)))
    capsys.readouterr()
    assert world.main("sweep", "--dry-run") == 0
    assert "1 settled, 0 newly marked, nothing recorded" in capsys.readouterr().out and len(world.load()) == 1
    assert world.main("sweep", "--json") == 0
    assert json.loads(capsys.readouterr().out)["rows"][0]["what"] == "settled" and world.load() == []
    monkeypatch.setattr(world.store, "load", lambda: (_ for _ in ()).throw(Unreachable("x", "no route")))
    assert world.main("sweep") == 3
