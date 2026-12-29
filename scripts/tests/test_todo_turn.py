"""`agentops todo`: whose move an entry is, requests of other tools, and the same page for agents."""
from __future__ import annotations

import json
import sys
from datetime import timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import todo_support as support  # noqa: E402
from operator_todo import screen, text, turn  # noqa: E402
from operator_todo.store import StoreError, Unreachable  # noqa: E402
from test_todo import decision, ending, with_commands, world  # noqa: E402, F401
from vt import Play  # noqa: E402


def entry_of(world, key):  # noqa: F811
    return next(e for e in world.load() if e.key == key)


def foreign(world, request_id="req_other-tool", title="Sign the seed order"):  # noqa: F811
    packet = {"schema": "operator-request/v1", "kind": "manual-effect", "required_outcome": title, "reason": "Only you can sign.",
              "execution": {"host": "-", "directory": "-", "intended_identity": "you", "target": "seeds", "inputs": []},
              "procedure": {"version": "seeds/v1", "steps": [{"step_id": "sign", "instruction": "Sign it."}]},
              "blocker": {"condition": "The order", "checked_at": text.stamp(text.now()), "source_revisions": [],
                          "fresh_until": text.stamp(text.now() + timedelta(days=3))}}
    world.owner("publish", {"request_id": request_id, "packet": packet, "idempotency_key": "k",
                            "dependants": [{"work_item_id": 31, "session_id": "seeds-session"}]})
    return request_id


def test_whose_move_it_is(world):  # noqa: F811
    with_commands(world, "true")
    (entry,), now = world.load(), text.now()
    assert turn.of(entry).yours
    entry.doubt = {"reason": "Its pull request is closed.", "at": text.stamp(now)}
    assert turn.of(entry).who == turn.AGENTS and "Its pull request is closed." in turn.of(entry).words
    assert turn.of(entry, now + timedelta(hours=25)) == turn.Turn(turn.USER, "not confirmed")
    entry.at_step = 1  # the user is in the middle of it
    assert turn.of(entry).yours
    entry.at_step, entry.doubt = 0, {**entry.doubt, "seen": "here"}  # only this page knows it, so nobody was asked
    assert turn.of(entry).yours
    entry.doubt = None
    world.store.ask(entry, "Which tap?")
    (entry,) = world.load()
    assert turn.of(entry).who == turn.AGENTS
    assert turn.of(entry, now + timedelta(hours=25)) == turn.Turn(turn.USER, "no answer")
    world.store.note_question(entry, "no-answer", why="Two tries found nothing.", tries=2)
    assert turn.of(world.load()[0]).yours
    world.store.answer(world.load()[0], "The blue one.")
    (entry,) = world.load()
    assert turn.of(entry).yours
    world.store.later(entry, text.stamp(now + timedelta(days=2)))
    assert turn.of(world.load()[0]).who == turn.LATER
    world.store.delegate(world.load()[0], person=False)
    assert turn.of(world.load()[0]).who == turn.AUTHOR


def test_a_new_reason_for_a_doubt_gives_no_more_time(world):  # noqa: F811
    with_commands(world, "true")
    (entry,) = world.load()
    world.store.mark(entry, "One reason.")
    first = entry.doubt["at"]
    world.owner.offset = timedelta(hours=3)
    entry.doubt["at"] = first = text.stamp(text.parse_time(first) - timedelta(hours=5))
    world.store.mark(entry, "Another reason.")
    assert world.load()[0].doubt == {"reason": "Another reason.", "at": first}


def test_a_question_leaves_the_list_and_comes_back_first_with_its_answer(world):  # noqa: F811
    decision(world, key="which", title="Pick a herb", items=[1, 2, 3])
    with_commands(world, "true")
    play = Play(world).until("read", "2 for you").do("/", "Find", "water\r", "Enter run", "a", "Your question", "Which tap?\r",
                                                     ("asked, sent in 10 s", "2 for you"))
    play.press("q").end()
    play = Play(world).until("read", "1 for you", "With agents: 1 question. o shows them.", gone=["Water the herb bed"])
    play.do("/", "Find", "water\r", "you asked: received").press("q").until("q quit")  # it can still be found
    play.do("o", ("With agents. It comes back with the answer", "1 Water the herb bed", "you asked: received"), "1", "Enter open",
            "\r", ("You asked", "Which tap?", "Enter run")).press("q").until("q quit").press("q").end()
    world.store.answer(entry_of(world, "water-the-herbs"), "The blue one.")
    play = Play(world).until("read", "2 for you", "> 1 Water the herb bed", "answered", "New answer.")
    play.press("q").end()


def test_the_plain_list_counts_only_what_is_the_users_move(world, capsys):  # noqa: F811
    decision(world, key="which", title="Pick a herb")
    with_commands(world, "true")
    world.store.ask(entry_of(world, "water-the-herbs"), "Which tap?")
    capsys.readouterr()
    assert world.main("--plain") == 0
    shown = capsys.readouterr().out
    assert "1 thing waits for you" in shown and "1 with agents" in shown and "Water the herb bed" not in shown
    assert world.main("--json") == 0
    rows = {e["key"]: e for e in json.loads(capsys.readouterr().out)["entries"]}
    assert (rows["which"]["turn"], rows["water-the-herbs"]["turn"]) == ("user", "agents")
    assert rows["water-the-herbs"]["turn_why"].startswith("you asked") and rows["water-the-herbs"]["turn_until"]


@pytest.mark.parametrize("columns", [80, 120])
def test_agents_get_the_same_rows_and_keys_as_the_screen(world, capsys, columns):  # noqa: F811
    decision(world, key="which", title="Pick a herb")
    with_commands(world, "true")
    capsys.readouterr()

    def same(play, *argv):
        assert world.main("view", *argv, "--json", "--width", str(columns)) == 0
        model = json.loads(capsys.readouterr().out)
        shown = " ".join(play.screen.text.split())
        for row in model["rows"] + [f"{k['key']} {k['does']}" for k in model["keys"]]:
            assert " ".join(row.split()) in shown, row
        return model

    play = Play(world, size=(45, columns)).until("read", "2 for you")
    model = same(play)
    assert [e["turn"] for e in model["entries"]] == ["user", "user"] and [k["key"] for k in model["keys"]][0] == "Enter"
    for key in ("which", "water-the-herbs"):
        play.do("/", "Find", ("herb bed" if key != "which" else "pick") + "\r", "i all details")
        model = same(play, key)
        assert model["turn"] == "user" and ("Enter" in model["missing_keys"]) == (key == "which")
        play.press("q").until("q quit")
    play.press("q").end()


def test_status_needs_no_server(world, capsys, monkeypatch):  # noqa: F811
    assert world.main("status") == 3 and "not read yet" in capsys.readouterr().out
    decision(world, key="which", title="Pick a herb")
    with_commands(world, "true")
    world.store.ask(entry_of(world, "water-the-herbs"), "Which tap?")
    Play(world).until("read", "1 for you").press("q").end()
    capsys.readouterr()
    world.owner.down = True
    assert world.main("status") == 0
    assert capsys.readouterr().out.startswith("1 for you, 1 with agents, read ")
    real = text.now
    monkeypatch.setattr(text, "now", lambda: real() + timedelta(hours=2))
    assert world.main("status") == 0 and "may be out of date" in capsys.readouterr().out
    assert world.main("status", "--json") == 0
    assert json.loads(capsys.readouterr().out) | {"at": 0} == {"schema": "agentops-todo-status/v1", "at": 0, "old": True, "for_you": 1, "to_sit_down_for": 0,
                                                               "with_agents": 1, "later": 0, "kept_here": 0}


def test_status_after_the_user_finished_something(world, capsys):  # noqa: F811
    with_commands(world, "true")
    Play(world).until("read").do("\r", "Enter run", "\r", "Enter it worked", "\r", "done, sent").press("q").end()
    capsys.readouterr()
    assert world.main("status") == 0 and capsys.readouterr().out.startswith("0 for you, read ")


def test_status_leaves_out_what_was_taken_back(world, capsys):  # noqa: F811
    with_commands(world, "true")
    app = screen.App(world.store, world.library)
    app.refresh()
    world.owner.down = True
    for _ in range(2):
        app.hold(app.entries[0], "asked", "ask", leaves=False, question="Which tap?")
        app.send_now(app.acts)
        capsys.readouterr()
        assert world.main("status") == 0 and "1 for you, 1 not sent yet" in capsys.readouterr().out
        app.undo()
        capsys.readouterr()
        assert world.main("status") == 0 and "not sent" not in capsys.readouterr().out


def test_status_after_not_now(world, capsys):  # noqa: F811
    with_commands(world, "true")
    Play(world).until("read").do("z", "tomorrow", "1", "u takes it back").press("q").end()
    capsys.readouterr()
    assert world.main("status") == 0 and capsys.readouterr().out.startswith("0 for you, read ")


# Requests of other tools

def write(world, **over):  # noqa: F811
    path = world.bed / "entry.json"
    path.write_text(json.dumps(support.entry(**{"key": "sign-the-order", "title": "Sign the seed order", "action": None,
                                                "steps": [{"say": "Sign it."}], **over})))
    return str(path)


def test_an_entry_stands_for_the_request_of_another_tool(world, capsys):  # noqa: F811
    request = foreign(world)
    assert world.main("show", request) == 0
    shown = capsys.readouterr().out
    assert "Sign the seed order" in shown and "is not an instruction" in shown and f"agentops todo adopt {request}" in shown
    assert world.main("adopt", request, write(world), "--dry-run") == 0 and world.load() == []
    assert world.main("adopt", request, write(world)) == 0
    loaded = world.store.load()
    assert [e.adopts for e in loaded.entries] == [request] and loaded.others == [] and 31 in loaded.entries[0].items
    capsys.readouterr()
    assert world.main("show", request, "--json") == 0 and json.loads(capsys.readouterr().out)["entry"] == "sign-the-order"
    assert world.main("adopt", request, write(world, key="twice")) != 0 and "stands for it already" in capsys.readouterr().err
    assert world.main("add", write(world, title="Sign the order of seeds")) == 0  # a correction keeps the link
    assert world.load()[0].adopts == request


def test_closing_the_entry_reports_to_the_request_once(world, capsys):  # noqa: F811
    request = foreign(world)
    world.main("adopt", request, write(world))
    assert world.main("sweep") == 0 and world.owner.requests[request]["state"] == "open"
    world.store.done(world.load()[0], "Done by hand.", by_user=True)
    capsys.readouterr()
    assert world.main("sweep") == 0 and f"reported: sign-the-order: to the request {request}" in capsys.readouterr().out
    assert world.owner.requests[request]["state"] == "reported-performed"
    note = world.owner.history[request][-1]["details"]["note"]
    assert "The entry sign-the-order stands for this" in note and "Done by hand." in note and "recorded by program" in note
    assert world.main("sweep") == 0 and "reported:" not in capsys.readouterr().out


def test_only_the_last_outcome_is_reported(world, capsys):  # noqa: F811
    request = foreign(world)
    world.main("adopt", request, write(world))
    world.store.done(world.load()[0], "Done by hand.", by_user=True)
    world.owner.offset = timedelta(minutes=5)
    assert world.main("adopt", request, write(world), "--again", "It has to be signed twice.") == 0
    world.store.close_for_good(world.load()[0], "Not worth it.")
    capsys.readouterr()
    assert world.main("sweep") == 0
    shown = capsys.readouterr().out
    assert shown.count("reported:") == 1 and "not reported" not in shown
    assert world.owner.requests[request]["state"] == "withdrawn"
    assert any("closed there: dropped. " in str(e["details"]) and "Not worth it." in str(e["details"]) for e in world.owner.history[request])
    assert [e.key for e, _ in world.store.recently_closed()[1]] == ["sign-the-order"]  # so u can bring it back


def test_the_page_names_the_request_that_the_entry_stands_for(world, capsys):  # noqa: F811
    request = foreign(world, title="Seed order 12: signature")
    world.main("adopt", request, write(world))
    world.main("add", write(world, title="Sign the order of seeds"))  # a correction keeps it
    capsys.readouterr()
    play = Play(world).until("read", "1 for you").do("\r", ("Stands for", "| Seed order 12: signature", "That is a request of another tool."))
    play.press("q").until("q quit").press("q").end()
    assert world.main("show", "sign-the-order", "--json") == 0
    assert json.loads(capsys.readouterr().out)["stands_for"] == {"request": request, "title": "Seed order 12: signature"}


@pytest.mark.parametrize("case", ["no link", "no step", "no step takes it"])
def test_withdrawing_a_request_says_what_really_happened(world, capsys, case):  # noqa: F811
    request = foreign(world)
    row = world.owner.requests[request]
    if case == "no link":
        row["dependants"][0]["state"] = "withdrawn"
    elif case == "no step":
        row["packet"]["procedure"]["steps"] = []
    else:
        real = world.store.invoke

        def invoke(operation, arguments):
            if operation == "progress":
                raise StoreError("step-transition-refused")
            return real(operation, arguments)

        world.store.invoke = invoke
    before = len(world.owner.history[request])
    capsys.readouterr()
    code = world.main("withdraw", request, "--reason", "Overtaken.")
    out, err = capsys.readouterr()
    if case == "no link":
        assert code != 0 and out == "" and "nothing was withdrawn" in err and row["state"] == "open"
        assert len(world.owner.history[request]) == before
    else:
        assert code == 0 and out == "withdrawn; the reason could not be kept with it\n"
        assert world.owner.requests[request]["state"] == "withdrawn"


def test_a_withdrawn_entry_leaves_the_request_open(world):  # noqa: F811
    request = foreign(world)
    world.main("adopt", request, write(world))
    world.store.withdraw(world.load()[0], "Written badly.")
    assert world.main("sweep") == 0 and len(world.store.load().others) == 1


def test_a_request_of_another_tool_can_be_withdrawn_with_a_reason(world, capsys):  # noqa: F811
    request = foreign(world)
    capsys.readouterr()
    assert world.main("withdraw", request, "--reason", "Overtaken by the new order.") == 0
    assert capsys.readouterr().out == "withdrawn\n"
    assert world.owner.requests[request]["state"] == "withdrawn"
    assert any("Overtaken by the new order." in str(e["details"]) for e in world.owner.history[request])
    assert world.main("withdraw", request, "--reason", "Again.") != 0 and "withdrawn already" in capsys.readouterr().err
    assert world.main("show", "req_nothing") != 0
    with_commands(world, "true")
    with pytest.raises(StoreError, match="use its name"):
        world.store.foreign(world.load()[0].request_id)
