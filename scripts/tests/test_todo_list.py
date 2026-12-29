"""`agentops todo`: finding and choosing in the list, and help for the author of an entry."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import todo_support as support  # noqa: E402
from operator_todo import entry as entries, lane, screen, text  # noqa: E402, F401
from operator_todo.entry import EntryError  # noqa: E402, F401
from operator_todo.store import Unreachable  # noqa: E402, F401
from vt import Play  # noqa: E402
from test_todo import leave, world  # noqa: E402, F401

BY_HAND = {"action": None, "steps": [{"say": "Do it."}]}


# The author's side

@pytest.mark.parametrize("form", ["steps", "decide", "action"])
def test_the_example_is_refused_until_every_blank_is_filled(world, capsys, form):  # noqa: F811
    assert world.main("add", "--example", form) == 0
    doc = json.loads(capsys.readouterr().out)
    with pytest.raises(EntryError):
        entries.from_input(doc)
    full = support.entry(**({} if form == "action" else {"action": None}))
    filled = {**doc, **{k: full[k] for k in ("key", "title", "why", "waiting", "precondition", "expected", "way_back", "done_when", "no_routine")}}
    filled |= {"steps": [{"say": "Open the tap."}]} if form == "steps" else {"action": full["action"]} if form == "action" else {
        "options": [{**o, "label": f"Bed {n}", "outcome": "It is watered."} for n, o in enumerate(doc["options"])]}
    assert entries.from_input(filled).key == "water-the-herbs"
    with pytest.raises(EntryError, match="`way_back` still holds the text of the example"):
        entries.from_input({**filled, "way_back": doc["way_back"]})


@pytest.mark.parametrize("over, says, never", [
    ({"titel": "x"}, "titel (did you mean title?)", "options"),
    ({"action": None, "steps": ["open the tap"]}, "number 1 is not a JSON object", "give a reviewed"),
    ({"action": None, "steps": [{"say": "a"}, {"say": "x", "cmd": "ls"}]}, "number 2 has the unknown cmd", "give a reviewed"),
    ({"action": None, "steps": [{"run": "ls"}]}, "number 1 lacks say", "give a reviewed"),
    ({"kind": "decide", "action": None, "options": [{"label": "A", "outcome": "x"},
                                                    {"label": "B", "outcome": "y", "recommend": True}]},
     "unknown recommend (did you mean recommended?)", "2 to 6"),
    ({"where": "garden-pi"}, '{"host": "-", "directory": "-"} if the step is on a website', "options"),
    ({"action": {"repo": "garden", "id": "water-plant", "params": {}}}, "It has: hang-sign, water-plants", "options"),
    ({"action": {"repo": "garden", "id": "water-plants", "params": {"bed": "tulips", "minutes": 3}}}, "one of herbs, roses", "x"),
    ({"action": {"repo": "garden", "id": "water-plants", "params": {"bed": "herbs", "minutes": 99}}}, "from 1 to 10", "options"),
])
def test_a_refusal_says_what_to_write(world, capsys, over, says, never):  # noqa: F811
    assert world.add(**over) == 2
    said = capsys.readouterr().err
    assert says in said and never not in said.replace("example", "")


def test_a_wrong_name_gets_the_near_one_and_a_number_is_no_name(world, capsys):  # noqa: F811
    world.add()
    assert "its name for the user is water-the-herbs" in capsys.readouterr().out
    for given, says in (("water-herbs", "did you mean water-the-herbs?"), ("1", "is a place in the list")):
        assert world.main("show", given) == 2 and world.main("withdraw", given, "--reason", "x") == 2
        assert capsys.readouterr().err.count(says) == 2
    world.main("withdraw", "water-the-herbs", "--reason", "It rained")
    assert world.main("withdraw", "water-the-herbs", "--reason", "It rained") == 2
    said = capsys.readouterr().err
    assert "no longer open (withdrawn" in said and "It rained" in said


# The list

def three(world):  # noqa: F811
    """In this order: 1 water-the-herbs, 2 sign-letter, 3 paint-fence."""
    world.add(items=[1, 2, 3])
    world.add(key="sign-letter", title="Sign the spring letter", items=[1, 2], minutes=2, **BY_HAND)
    world.add(key="paint-fence", title="Paint the garden fence", items=[1], minutes=40, **BY_HAND)


def test_numbers_stay_when_one_is_done_and_new_ones_follow(world):  # noqa: F811
    three(world)
    app = screen.App(world.store, world.library)
    app.refresh()
    assert [(e.number, e.key) for e in app.visible()] == [(1, "water-the-herbs"), (2, "sign-letter"), (3, "paint-fence")]
    world.store.done(app.entries[0], "Done.", by_user=True)
    world.add(key="most-urgent", items=[1, 2, 3, 4, 5], **BY_HAND)
    app.refresh(keep=True)
    assert [(e.number, e.key) for e in app.visible()] == [(2, "sign-letter"), (3, "paint-fence"), (4, "most-urgent")]
    app.refresh()
    assert [e.number for e in app.visible()] == [1, 2, 3] and app.visible()[0].key == "most-urgent"


def test_a_number_opens_the_same_entry_after_another_is_done(world):  # noqa: F811
    three(world)
    play = Play(world).until("read", "q quit").do("2", "q back", "d", "How far", "1", ("2 for you", "done, sent"))
    play.do("2", "no entry with that number here", "3", ("Paint the garden fence", "q back"))
    leave(play)


def test_finishing_one_does_not_check_the_others_again(world, monkeypatch):  # noqa: F811
    three(world)
    app, checked = screen.App(world.store, world.library), []
    monkeypatch.setattr(app, "close_finished", lambda: checked.append(1) or [])
    app.refresh()
    app.refresh(keep=True)
    assert checked == [1]


def test_find_opens_the_one_or_goes_through_several(world):  # noqa: F811
    three(world)
    world.store.later(world.load()[2], text.stamp(world.owner.now() + support.timedelta(days=2)))
    play = Play(world).until("read", "q quit").do("/", "Find a name", "sign-letter\r", ("Sign the spring letter", "q back"), "q", "q quit")
    play.do("/", "Find a name", "FENCE paint\r", ("Paint the garden", "q back"), "q", "Later: 1, back on")
    play.do("/", "Find a name", "e\r", "3 entries fit", "/", "Find a name", "tulips\r", "No open entry has that")
    play.do("/", "Find a name", "\x1b", "q quit").press("q").end()


@pytest.mark.parametrize("width", [30, 60, 80, 200])
def test_the_chosen_entry_and_the_plain_list_tell_everything(world, width):  # noqa: F811
    long = "The volunteers want to know which beds they can plant on Saturday, and the printer needs the pictures by noon."
    for number in range(30):
        world.add(key=f"job-{number}", title=f"Label bed {number}", waiting=long, **BY_HAND)
    found, width = world.load(), min(width, 100)
    rows = screen.list_lines(found, width)
    assert all(text.cells(row) <= width for row in rows) and not any(row.startswith("|   1") for row in rows)
    assert " ".join(row[2:].strip() for row in rows).count(long) == 30 and sum("Name: " in row for row in rows) == 30
    app = lane.Shown(world.store, width)
    app.entries = found
    app.give_numbers({})
    _, body, _ = screen.list_rows(app, found, found[20], width)
    told = " ".join(row.strip().removeprefix("| ") for row in body)
    assert told.count(long) == 1 and "Label bed" in told and all(text.cells(row) <= width for row in body)


def test_keys_are_not_cut_and_hours_are_round():
    keys = ["up/down choose", "r read again", "q quit"]
    assert text.beside(keys, 30) == ["up/down choose   r read again", "q quit"]
    assert [text.effort(m) for m in (59, 60, 90, 358)] == ["59 min", "1 h", "1.5 h", "6 h"]


def test_a_mark_does_not_cut_the_title_of_the_chosen_entry(world):  # noqa: F811
    title = "Copy the garden photographs to the drive in the shed"
    world.add(title=title)
    world.store.ask(world.load()[0], "Which drive?")
    # drawn as chosen, whoever has to move on it
    for width in (80, 60, 34):
        app = lane.Shown(world.store, width)
        app.take(world.store.load(), keep=False)
        _, body, _ = screen.list_rows(app, app.entries, app.entries[0], width)
        shown = " ".join(" ".join(row.strip().removeprefix("| ") for row in body).split())
        assert title in shown and "you asked: received" in shown and all(text.cells(row) <= width for row in body)


def test_reading_again_without_the_server_keeps_the_list(world, tmp_path):  # noqa: F811
    three(world)
    away, real = tmp_path / "away", world.store.invoke

    def invoke(operation, arguments):
        if away.exists():
            raise Unreachable("owner-transport-failed", "no route")
        return real(operation, arguments)

    world.store.invoke = invoke
    play = Play(world).until("read", "q quit", gone=["loading"])
    away.touch()
    play.do("r", ("NOT REACHED, read", "3 for you"))
    away.unlink()
    play.press("r").until("3 for you", gone=["NOT REACHED"]).press("q")
    assert play.end() == 0
