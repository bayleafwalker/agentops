"""`agentops todo`: finding and choosing in the list, and help for the author of an entry."""
from __future__ import annotations

import json

import pytest
import todo_support as support
from operator_todo import entry as entries
from operator_todo.entry import EntryError
from test_todo import world  # noqa: F401 - the fixture


# The author's side

@pytest.mark.parametrize("form", ["steps", "decide", "action"])
def test_the_example_is_refused_until_every_blank_is_filled(world, capsys, form):  # noqa: F811
    assert world.main("add", "--example", form) == 0
    doc = json.loads(capsys.readouterr().out)
    with pytest.raises(EntryError):
        entries.from_input(doc)
    full = support.entry()
    filled = {**doc, **{k: full[k] for k in ("key", "title", "why", "waiting", "precondition", "expected", "way_back")}}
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
    ({"where": "garden-pi"}, '{"host": "garden-pi", "directory": "-"}', "options"),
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
