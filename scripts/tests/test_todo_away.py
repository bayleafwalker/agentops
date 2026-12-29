"""`agentops todo` when the server does not answer, and when an act is taken back after it was sent."""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from operator_todo import lane, origin, pages, screen, text  # noqa: E402
from operator_todo.store import REPLACED, StoreError, Unreachable  # noqa: E402
from test_todo import decision, ending, with_commands, world  # noqa: E402, F401
from test_todo_frames import SESSION, session  # noqa: E402, F401
from vt import Play  # noqa: E402

DONE = "performed-reported"
KINDS = [("done", {"note": "Done by hand.", "facts": {"how": "hand", "checked": "no"}}, True), ("ask", {"question": "Which tap?"}, False),
         ("partly", {"left": "The roses"}, False), ("later", {"until": text.stamp(text.now().replace(year=2099))}, True),
         ("drop", {"reason": "Not needed"}, True), ("delegate", {"person": False, "could_have": True, "remark": "You choose"}, True)]


def recorded(world, action=DONE):  # noqa: F811
    return sum(e["action"] == action for rows in world.owner.history.values() for e in rows)


def writes(world):  # noqa: F811
    return sum(map(len, world.owner.history.values()))


def app_of(world):  # noqa: F811
    app = screen.App(world.store, world.library)
    app.refresh()
    return app


def do(app, what, args, leaves=True, typed="", entry=None):
    app.hold(entry or app.entries[0], what, what, leaves=leaves, typed=typed, **args)
    app.send_now(app.acts)


@pytest.mark.parametrize("what, args, leaves", KINDS, ids=[k[0] for k in KINDS])
def test_an_act_without_the_server_is_sent_once_later(world, what, args, leaves):  # noqa: F811
    with_commands(world, "true")
    app, before = app_of(world), writes(world)
    world.owner.down = True
    do(app, what, args, leaves)
    assert (app.visible() == []) == leaves and writes(world) == before and "Kept here" in app.farewell[-1]
    assert len(world.store.outbox.read()) == 1 and world.store.outbox.path.stat().st_mode & 0o777 == 0o600
    assert world.store.outbox.flush() == []  # still away
    world.owner.down = False
    ((row, how, _),) = world.store.outbox.flush()
    after = writes(world)
    assert how == "sent" and row["what"] == what and after > before
    assert world.store.outbox.read() == [] == world.store.outbox.flush() and writes(world) == after


@pytest.mark.parametrize("what, args, leaves", KINDS, ids=[k[0] for k in KINDS])
def test_an_act_whose_answer_was_lost_is_not_recorded_twice(world, what, args, leaves):  # noqa: F811
    """The server had it, and then the line went down or this program was killed."""
    with_commands(world, "true")
    app, real, lost = app_of(world), world.store.do, []

    def do_and_lose(*given):
        real(*given)
        lost.append(1)
        raise Unreachable("no-answer", "the server did not answer")

    world.store.do = do_and_lose
    do(app, what, args, leaves)
    world.store.do, after = real, writes(world)
    assert lost and len(world.store.outbox.read()) == 1
    assert [how for _, how, _ in world.store.outbox.flush()] == ["sent"] and writes(world) == after


def test_the_record_names_who_did_it_and_not_who_sent_it(world, monkeypatch):  # noqa: F811
    with_commands(world, "true")
    app = app_of(world)
    world.owner.down = True
    do(app, "done", {"note": "Done by hand."})
    world.owner.down = False
    monkeypatch.setattr(origin, "ancestors", lambda: ["systemd"])
    world.store.outbox.flush()
    assert ending(world)["by"]["detail"] == "bash < kitty"


def test_the_file_holds_no_secret(world):  # noqa: F811
    with_commands(world, "true")
    app = app_of(world)
    world.owner.down = True
    do(app, "ask", {"question": "Is password: hunter2 right?"}, False, "Is password: hunter2 right?")
    assert "hunter2" not in world.store.outbox.path.read_text()


def test_a_change_meanwhile_records_nothing_and_offers_the_words_again(world, tmp_path):  # noqa: F811
    with_commands(world, "true")
    app = app_of(world)
    world.owner.down = True
    do(app, "ask", {"question": "Which tap?"}, False, "Which tap?")
    world.owner.down = False
    with_commands(world, "true", "false")
    assert [how for _, how, _ in world.store.outbox.flush()] == ["refused"]  # by the hourly sweep
    play = Play(world).until("read", "NOT RECORDED: Water the herb bed: ask", "a offers them again", "1 for you")
    play.do("\r", "step 1 of 2", "a", "Which tap?").press("\x1b").until("step 1 of 2").press("q").until("q quit").press("q").end()
    assert "Your words were: Which tap?" in " ".join(play.screen.text.split())
    assert world.store.outbox.read() == [] and not world.load()[0].questions


def test_the_whole_way_without_the_server(world, tmp_path):  # noqa: F811
    """The list from the copy, a command, the outcome; then the server is back."""
    mark, down = world.bed / "ran", tmp_path / "down"
    with_commands(world, f"touch {mark}")
    decision(world, key="which", title="Pick a herb")
    Play(world).until("read", "2 for you").press("q").end()
    down.touch()

    def before():
        real = world.store.invoke

        def invoke(operation, arguments):
            if down.exists():
                raise Unreachable("no-answer", "the server did not answer")
            return real(operation, arguments)

        world.store.invoke = invoke

    play = Play(world, before=before).until("NOT REACHED", "2 for you").do("1", "Enter run")
    play.do("\r", ("The server does not answer; this was read", "Enter runs it all the same; this page does not ask again."))
    assert not mark.exists()
    play.do("\r", "Enter it worked: done")
    assert mark.exists()
    play.do("\r", ("1 for you", "u takes it back")).press("q").end()
    assert "Kept here, sent when the server answers: Water the herb bed: done" in " ".join(play.screen.text.split())
    assert recorded(world) == 0
    play = Play(world, before=before).until("NOT REACHED", "1 for you", "1 kept here, sent when the server answers")
    play.do("o", ("Kept here", "Water the herb bed: done")).press("q").until("q quit").press("q").end()
    down.unlink()
    play = Play(world, before=before).until("read", "1 for you", "Sent now: Water the herb bed: done", gone=["kept here"])
    play.press("q").end()
    assert recorded(world) == 1 and world.store.outbox.read() == []


def test_the_hourly_sweep_sends_it(world, capsys):  # noqa: F811
    with_commands(world, "true")
    app = app_of(world)
    world.owner.down = True
    do(app, "done", {"note": "Done by hand."})
    world.owner.down = False
    assert world.main("sweep", "--dry-run") == 0 and recorded(world) == 0
    assert world.main("sweep") == 0 and recorded(world) == 1
    assert world.main("sweep") == 0 and recorded(world) == 1


@pytest.mark.parametrize("arrived", [False, True])
def test_what_is_kept_can_be_taken_back(world, arrived):  # noqa: F811
    with_commands(world, "true")
    app, real = app_of(world), world.store.do
    if arrived:
        def do_and_lose(*given):
            real(*given)
            raise Unreachable("no-answer", "the server did not answer")
        world.store.do = do_and_lose
    else:
        world.owner.down = True
    do(app, "done", {"note": "Done by hand."})
    app.undo()
    assert "Taken back: Water the herb bed" in app.message and len(app.visible()) == 1
    world.owner.down, world.store.do = False, real
    assert [how for _, how, _ in world.store.outbox.flush()] == ["reopened" if arrived else "dropped"]
    (entry,) = world.load()
    assert entry.state == "open" and recorded(world) == arrived and entry.again.startswith("Reopened by the user") == arrived


@pytest.mark.parametrize("what, args, leaves", [k for k in KINDS if k[2]], ids=[k[0] for k in KINDS if k[2]])
def test_an_act_can_be_taken_back_after_it_was_sent(world, what, args, leaves):  # noqa: F811
    with_commands(world, "true", "true")
    app = app_of(world)
    world.store.save_walk(app.entries[0], {**world.store.walk(app.entries[0]), "at": 1, "done": [1]})
    do(app, what, args)
    assert app.visible() == []
    app.undo()
    assert "Open again: Water the herb bed. Its author may have acted on it already." in app.message
    (entry,) = app.visible()
    assert entry.number == 1 and entry.state == "open" and not entry.later and not entry.delegated and world.store.walk(entry)["done"] == [1]
    rows = lane.results(world.store, text.now().replace(year=2000))
    assert any(r["what"] == "reopened" and "Reopened by the user" in r["note"] for r in rows) == (what in ("done", "drop"))
    app.undo()
    assert "Nothing to take back" in app.message


def test_a_question_that_was_sent_stays(world):  # noqa: F811
    with_commands(world, "true")
    app = app_of(world)
    do(app, "ask", {"question": "Which tap?"}, False)
    app.undo()
    assert "is with its author already" in app.message and world.load()[0].open_question


def test_nothing_is_opened_twice_when_its_author_was_quicker(world):  # noqa: F811
    with_commands(world, "true")
    app = app_of(world)
    do(app, "done", {"note": "Done by hand."})
    world.store.put(app_entry(world), again="It rained")
    app.undo()
    assert "its author has put it on the list again" in app.message and len(world.load()) == 1


def app_entry(world):  # noqa: F811
    from operator_todo.entry import from_input
    return from_input({**SESSION, "key": "water-the-herbs"})


def test_the_user_brings_back_what_they_finished(world):  # noqa: F811
    with_commands(world, "true")
    world.store.done(world.load()[0], "Done by hand.", by_user=True)
    play = Play(world).until("read", "Nothing for you.").do("o", ("Finished by you", "1 Water the herb bed"), "1", "u bring it back",
                                                            "u", ("It is back on the list", "1 for you"))
    play.do("\r", "Reopened by the user").press("q").until("q quit").press("q").end()
    assert ending(world)["state"] == "open"


# The author takes it off while its page is open

@pytest.mark.parametrize("how", ["withdrawn", "replaced"])
def test_a_page_says_that_its_entry_was_withdrawn(world, tmp_path, monkeypatch, how):  # noqa: F811
    monkeypatch.setattr(screen, "AGAIN", 0.3)
    flag, mark = tmp_path / "gone", world.bed / "ran"
    with_commands(world, f"touch {mark}")

    def before():
        real = world.store.load

        def load():
            if flag.exists() and world.owner.requests:
                for entry in real().entries:
                    world.store.withdraw(entry, REPLACED if how == "replaced" else "The rain did it.")
            return real()

        world.store.load = load

    play = Play(world, before=before).until("read").do("\r", "Enter run")
    flag.touch()
    if how == "replaced":  # only for a moment, so nothing is said
        time.sleep(1.5)
        play.do("i", "Name:").press("q").until("Enter run")
        assert "left the list" not in play.screen.text
    else:
        play.until("This left the list while it was open", "The rain did it.", "i all details", gone=["Enter run"])
        play.do("\r", "not on the list any more", "d", "not on the list any more")
    play.press("q").until("Nothing for you.").press("q").end()
    assert not mark.exists()


def test_a_report_on_a_withdrawn_entry_does_not_promise_to_open_it(world):  # noqa: F811
    with_commands(world, "true")
    app = app_of(world)
    world.store.withdraw(world.load()[0], "The rain did it.")
    do(app, "ask", {"question": "Which tap?"}, False, "Which tap?")
    (news,) = app.news
    assert "It is not on the list any more. Its author withdrew it: The rain did it." in news
    assert "open it" not in news and "Your words were: Which tap?" in news


@pytest.mark.parametrize("arrived", [False, True])
@pytest.mark.parametrize("typed", ["Which tap?", "Step 1 of 1 failed: exit status 3\n$ false\nOutput:\nno water"])
def test_taken_back_while_kept_is_gone_from_everywhere_but_the_words(world, typed, arrived):  # noqa: F811
    with_commands(world, "true")
    app, real = app_of(world), world.store.do
    if arrived:
        def do_and_lose(*given):
            real(*given)
            raise Unreachable("no-answer", "the server did not answer")
        world.store.do = do_and_lose
    else:
        world.owner.down = True
    do(app, "ask", {"question": typed}, False, typed)
    assert "Kept here" in app.farewell[-1]
    app.undo()
    request = app.entries[0].request_id
    assert app.unsent == {request: typed} and "Your words are kept" in app.message and app.farewell == []
    shown = "\n".join([*map(str, app.list_page().body), *map(str, pages.Others(app).body())])
    assert "kept here" not in shown.lower() and "not sent yet" not in shown
    world.owner.down, world.store.do = False, real
    app.flushed(world.store.outbox.flush(), None)
    assert app.farewell == [] and world.store.outbox.read() == []
    assert app.news == ([f"It had reached its author before you took it back, so it stays: {app.entries[0].title}: ask"] if arrived
                        else [])


def test_a_farewell_tells_only_how_it_ended(world):  # noqa: F811
    with_commands(world, "true")
    app = app_of(world)
    world.owner.down = True
    do(app, "done", {"note": "Done."})
    world.owner.down = False
    app.flushed(world.store.outbox.flush(), None)
    assert app.farewell == ["Recorded: Water the herb bed: done."]
    app.undo()
    assert app.farewell == ["Open again: Water the herb bed."]


@pytest.mark.parametrize("away", [False, True])
def test_not_now_stands_under_later_at_once(world, away):  # noqa: F811
    with_commands(world, "true")
    app = app_of(world)
    world.owner.down = away
    do(app, "later", {"until": text.stamp(text.now().replace(year=2099))})
    if away:
        world.owner.down = False
        app.flushed(world.store.outbox.flush(), None)
    for _ in range(2):
        assert app.visible() == [] and "Later: 1, back on" in "\n".join(map(str, app.list_page().body))
        assert [(part, e.key) for part, e, _ in pages.Others(app).rows_of()] == [("later", "water-the-herbs")]
        app.refresh(keep=True)
    app.undo()
    assert [e.later for e in app.visible()] == [""]


def test_what_is_refused_later_says_that_its_author_withdrew_it(world):  # noqa: F811
    with_commands(world, "true")
    app = app_of(world)
    world.owner.down = True
    do(app, "done", {"note": "Done."})
    world.owner.down = False
    world.store.withdraw(world.load()[0], "The rain did it.")
    app.flushed(world.store.outbox.flush(), None)
    assert app.news == ["NOT RECORDED: Water the herb bed: done. Its author withdrew it: The rain did it."]
    assert app.farewell == app.news


def slow_server(world):  # noqa: F811
    """Long enough for several acts to be on their way together."""
    real = world.store.invoke

    def invoke(operation, arguments):
        time.sleep(0.02)
        return real(operation, arguments)

    world.store.invoke = invoke


@pytest.mark.parametrize("what", ["ask", "done"])
def test_acts_sent_together_are_each_recorded_once(world, what):  # noqa: F811
    keys = ("one", "two", "three", "four")
    for key in keys:
        with_commands(world, "true", key=key, title=f"Water bed {key}")
    app = app_of(world)
    slow_server(world)
    for entry in list(app.entries):
        args = {"question": f"Which tap for {entry.key}?"} if what == "ask" else {"note": "Done by hand."}
        app.hold(entry, what, what, leaves=what == "done", **args)
    app.send_now(app.acts)
    assert sorted(told.split(":")[0] for told in app.farewell) == ["Recorded"] * 4 and app.news == [] and len(app.sent) == 4
    if what == "ask":
        assert [len(e.questions) for e in world.load()] == [1] * 4
    else:
        assert recorded(world) == 4
    assert world.store.outbox.read() == []


def test_a_refusal_found_by_another_act_is_told_once_with_its_reason(world):  # noqa: F811
    for key in ("one", "two"):
        with_commands(world, "true", key=key, title=f"Water bed {key}")
    app = app_of(world)
    (entry,) = [e for e in app.entries if e.key == "two"]
    row = world.store.outbox.row(entry, "done", {"note": "Done.", "facts": None}, "done", leaves=True, typed="")
    real = world.store.outbox._alone

    def marked_meanwhile(name, wait=True):
        if name == "outbox.send":
            world.store.outbox.mark(row["id"], trouble="the server says no")
        return real(name, wait)

    world.store.outbox._alone = marked_meanwhile
    with pytest.raises(StoreError, match="the server says no"):
        world.store.outbox.send(row, entry)
    assert recorded(world) == 0 and world.store.outbox.read() == []


@pytest.mark.parametrize("by", ["this list", "the sweep", "the sweep, unheard"])
def test_u_takes_back_what_was_sent_last_also_if_it_had_to_wait(world, by):  # noqa: F811
    for key in ("one", "two"):
        with_commands(world, "true", key=key, title=f"Water bed {key}")
    app = app_of(world)
    first, second = app.entries
    do(app, "done", {"note": "Done."}, entry=first)
    world.owner.down = True
    do(app, "done", {"note": "Done."}, entry=second)
    world.owner.down = False
    rows = world.store.outbox.flush()
    if by != "the sweep, unheard":
        app.flushed(rows if by == "this list" else [], None)
        assert app.news == [f"Sent now: {second.title}: done"]
    else:
        app.undo()
        assert "This was sent just now" in app.message
    app.undo()
    assert [e.key for e in world.load()] == [second.key] and f"Open again: {second.title}" in app.message
    app.undo()
    assert len(world.load()) == 2


def test_u_waits_for_an_act_that_is_on_its_way(world):  # noqa: F811
    for key in ("one", "two"):
        with_commands(world, "true", key=key, title=f"Water bed {key}")
    app = app_of(world)
    first, second = app.entries
    do(app, "done", {"note": "Done."}, entry=first)
    slow_server(world)
    app.hold(second, "done", "done", note="Done.")
    app._send(app.acts[0])
    app.undo()
    assert app.message.startswith(f"This is being sent: {second.title}")
    assert first.key not in [e.key for e in world.load()]
    app.send_now(app.acts)
    app.undo()
    assert [e.key for e in world.load()] == [second.key]


def test_taking_back_while_it_is_sent_is_not_lost(world):  # noqa: F811
    with_commands(world, "true")
    app, real = app_of(world), world.store.do
    world.owner.down = True
    do(app, "done", {"note": "Done."})
    world.owner.down = False

    def do_and_undo(*given):
        real(*given)
        app.undo()

    world.store.do = do_and_undo
    app.flushed(world.store.outbox.flush(), None)
    assert [how for _, how, _ in world.store.outbox.flush()] == ["reopened"]
    assert len(world.load()) == 1


def test_a_damaged_outbox_is_no_obstacle(world):  # noqa: F811
    with_commands(world, "true")
    world.store.state_dir.mkdir(parents=True, exist_ok=True)
    for kept in ("{", "[1, {}]", json.dumps([{"what": "done"}])):
        world.store.outbox.path.write_text(kept)
        assert world.store.outbox.read() == [] == world.store.outbox.flush()
    os.unlink(world.store.outbox.path)
    with pytest.raises(StoreError):
        world.store.fetch("req_none")
