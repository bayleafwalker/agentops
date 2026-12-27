"""`agentops todo`: finding and choosing in the list, and help for the author of an entry."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import todo_support as support  # noqa: E402
from operator_todo import entry as entries, screen, text  # noqa: E402, F401
from operator_todo.entry import EntryError  # noqa: E402, F401
from operator_todo.store import Unreachable  # noqa: E402, F401
from test_todo import Screenplay, ending, world  # noqa: E402, F401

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
    world.add(key="paint-fence", title="Paint the garden fence", items=[1], minutes=90, **BY_HAND)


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
    play = Screenplay(world).until("q quit").press("2").until("[h] done").press("h").until("on your word?").press("y")
    play.until("Recorded as done.").press(" ").until("2 things wait").until("q quit").press("2")
    play.until("no entry with that number here").until("q quit").press("3").until("| Paint the garden fence").until("[q] back")
    play.press("qq").end()


def test_finishing_one_does_not_check_the_others_again(world, monkeypatch):  # noqa: F811
    three(world)
    app, checked = screen.App(world.store, world.library), []
    monkeypatch.setattr(app, "close_finished", lambda: checked.append(1))
    app.refresh()
    app.refresh(keep=True)
    assert checked == [1]


def test_find_opens_the_one_or_goes_through_several(world):  # noqa: F811
    three(world)
    world.store.later(world.load()[2], text.stamp(world.owner.now() + support.timedelta(days=2)))
    play = Screenplay(world).until("q quit").press("/").until("Find a name").press("sign-letter\r")
    play.until("| Sign the spring letter").until("[q] back").press("q").until("q quit")
    play.press("/").until("Find a name").press("FENCE paint\r").until("| Paint the garden").until("[q] back").press("q")
    play.until("back on").until("q quit").press("/").until("Find a name").press("e\r").until("3 entries fit").until("q quit")
    play.press("/").until("Find a name").press("tulips\r").until("No open entry has that").until("q quit")
    play.press("/").until("Find a name").press("q\r").until("q quit").press("q").end()


def test_only_the_quick_ones(world):  # noqa: F811
    three(world)
    play = Screenplay(world).until("2 take 10 min or less").until("f only the quick ones").press("f").until("f show all")
    assert "Paint" not in play.seen.split("\x1b[2J")[-1]
    play.press("f").until("Paint").until("q quit").press("q").end()
    app = screen.App(world.store, world.library)
    app.refresh()
    app.only_quick = True
    for entry in app.visible():
        world.store.done(entry, "Done.", by_user=True)
    app.refresh(keep=True)
    assert [e.key for e in app.visible()] == ["paint-fence"]  # never an empty screen while something waits


@pytest.mark.parametrize("width", [30, 60, 80, 200])
def test_the_chosen_entry_and_the_plain_list_tell_everything(world, width):  # noqa: F811
    long = "The volunteers want to know which beds they can plant on Saturday, and the printer needs the pictures by noon."
    for number in range(30):
        world.add(key=f"job-{number}", title=f"Label bed {number}", waiting=long, **BY_HAND)
    found, width = world.load(), min(width, 100)
    rows = screen.list_lines(found, width, place=20, room=24)
    assert len(rows) <= 24 and all(text.cells(row) <= width for row in rows)
    for told, times in ((rows, 1), (screen.list_lines(found, width), 30)):
        assert " ".join(row[2:].strip() for row in told).count(long) == times
        assert sum("Name: " in row for row in told) == times
    assert not any(row.startswith("|   1") for row in screen.list_lines(found, width))


def test_a_decision_shows_what_follows_before_it_is_recorded(world):  # noqa: F811
    world.add(kind="decide", action=None, options=[
        {"label": "Basil", "outcome": "Summer salads", "recommended": True}, {"label": "Mint", "outcome": "Tea\x20all year"}])
    play = Screenplay(world).until("q quit").press("\r").until("[d] decide").press("2").until("will follow:")
    play.until("| Tea all year").until("Record it?").press("n").until("Nothing was recorded.").press(" ")
    play.until("[q] back").press("qq").end()
    assert ending(world)["state"] == "open"


def test_keys_are_not_cut_and_hours_are_round():
    keys = ["up/down choose", "r read again", "q quit"]
    assert text.beside(keys, 30) == ["up/down choose   r read again", "q quit"]
    assert [text.effort(m) for m in (59, 60, 90, 358)] == ["59 min", "1 h", "1.5 h", "6 h"]


def test_a_mark_does_not_cut_the_title_of_the_chosen_entry(world):  # noqa: F811
    title = "Copy the garden photographs to the drive in the shed"
    world.add(title=title)
    world.store.ask(world.load()[0], "Which drive?")
    for place in (0, None):
        rows = screen.list_lines(world.load(), 80, place=place, room=20)
        assert title in rows[2] and "you asked, no answer yet *  by hand, 5 min" in rows[3]
        assert all(text.cells(row) <= 80 for row in rows)


def test_reading_again_without_the_server_keeps_the_list(world, tmp_path):  # noqa: F811
    three(world)
    away, real = tmp_path / "away", world.store.invoke

    def invoke(operation, arguments):
        if away.exists():
            raise Unreachable("owner-transport-failed", "no route")
        return real(operation, arguments)

    world.store.invoke = invoke
    play = Screenplay(world).until("q quit")
    away.touch()
    play.press("r").until("server cannot be reached").until("q quit")
    away.unlink()
    play.press("r").until("3 things wait").until("q quit").press("q")
    assert play.end() == 0
