"""`agentops todo`: one frame for every page, the same keys everywhere, and ten seconds to take an act back."""
from __future__ import annotations

import json
import os
import re
import signal
import sys
import termios
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import todo_support as support  # noqa: E402
from operator_todo import entry as entries, frame, lane, pages, screen, text  # noqa: E402
from operator_todo.store import Store, StoreError, Unreachable  # noqa: E402
from test_todo import LONG, decision, ending, leave, with_commands, world  # noqa: E402, F401
from vt import Play  # noqa: E402

SIZES = [(24, 80), (20, 60), (45, 140)]
SESSION = {"key": "plan-garden", "title": "Decide what the garden is for", "kind": "session", "minutes": 45,
           "why": "It is about what you like.", "waiting": "The plan.", "ready": "The drawing.", "expected": "Three sentences.",
           "open": "echo hello", "items": [1]}


def session(world, **over):  # noqa: F811
    world.store.put(entries.from_input({**SESSION, **over}))


def recorded(world):  # noqa: F811
    """How many events the server has."""
    return sum(map(len, world.owner.history.values()))


# Short paths

@pytest.mark.parametrize("size", SIZES)
def test_the_usual_outcomes_take_few_keys(world, size):  # noqa: F811
    """From the list to the list. Every key is one character here."""
    with_commands(world, "true", key="works")
    Play(world, size=size).until("read").do("\r", "Enter run", "\r", "Enter it worked: done", "\r", "done, sent in 10 s; u takes it back").press("q").end()
    assert ending(world, "works")["state"] == "done"
    with_commands(world, "true", key="elsewhere", where={"host": "garden-pi", "directory": "-"})
    Play(world, size=size).until("read").do("\r", "Enter copy", "\r", "Copied", "d", "done, sent in 10 s; u takes it back").press("q").end()
    assert ending(world, "elsewhere")["state"] == "done"
    decision(world, key="which")
    Play(world, size=size).until("read").do("\r", "1-3 select", "2", 'record "Mint"', "\r", "decided").press("q").end()
    assert ending(world, "which")["note"] == "Decision: Mint"
    with_commands(world, "true", key="tomorrow")
    Play(world, size=size).until("read").do("z", "When does it come back?", "1", "not now").press("q").end()
    assert next(e for e in world.load() if e.key == "tomorrow").later
    session(world)
    Play(world, size=size).until("read").do("\r", "Enter open it", "\r", "How far did you get?", "1", "done, sent").press("q").end()
    assert ending(world, "plan-garden")["state"] == "done"
    with_commands(world, "echo no paper; exit 3", key="fails")
    Play(world, size=size).until("read").do("\r", "Enter run", "\r", "Enter tell its author", "\r", "Enter send", "\r", "reported").press("q").end()
    assert "no paper" in next(e for e in world.load() if e.key == "fails").questions[0]["question"]


def test_the_next_entry_is_chosen_after_an_outcome(world):  # noqa: F811
    for n in (1, 2, 3):
        with_commands(world, "true", key=f"thing-{n}", title=f"Thing {n}")
    one, two, three = (e.title for e in world.load())
    play = Play(world).until("read", f"> 1 {one}").do("z1", (f"> 2 {two}", "2 for you"), "m1", (f"> 3 {three}", "1 for you"))
    play.do("z1", "Nothing for you.", "u", (f"> 3 {three}", "Taken back")).press("q").end()


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("wrong", ["yhwe%", "\x1b[A\x1b[A\x1b[A\x1b[A\x1b[A", "88888", "\t\x02\x1b[15~+-", "fgtbl"])
def test_wrong_keys_leave_the_page_as_it_is(world, size, wrong):  # noqa: F811
    with_commands(world, "tap --open")
    decision(world, key="which", title="Which herb")
    before = recorded(world)
    play = Play(world, size=size).until("read")
    numbers = {e.key: str(n) for n, e in enumerate(world.load(), 1)}
    play.press(numbers["water-the-herbs"]).until("tap --open", "q back")
    rows = [r for r in play.screen.rows if r.startswith("Water the herb bed") or r == "tap --open"]
    for key in re.findall(r"\x1b\[\d*~|\x1b\[A|.", wrong, re.S):
        play.press(key).until("q ")
        if "How far did you get?" in play.screen.text:  # h and w are d now, and say so
            play.press("q").until("tap --open")
        assert [r for r in play.screen.rows if r.startswith("Water the herb bed") or r == "tap --open"] == rows
        assert len(play.screen.rows) == size[0]
    leave(play)
    assert recorded(world) == before


def test_numbers_typed_on_the_list_record_nothing(world):  # noqa: F811
    with_commands(world, "true")
    decision(world, key="which", title="Which herb")
    before = recorded(world)
    number = next(str(n) for n, e in enumerate(world.load(), 1) if e.key == "which")
    play = Play(world).until("read").press(number * 2).until("Which herb", "1-3 select")
    leave(play)
    assert recorded(world) == before


# A page

def test_text_has_a_cursor(world):  # noqa: F811
    with_commands(world, "true")
    play = Play(world).until("read").do("\r", "q back", "a", "Your question", "tich", "> tich")
    play.do("\x1b[D\x1b[D\x1b[D", "> tich", "\x7fWh", "> Which")
    play.do("\x1b[F", "> Which", " tap", "> Which tap", "\x1b[H", "> Which tap", "\x1b[3~w", "> which tap")
    assert play.screen.modes["25"] and play.screen.column == 3
    play.do("\x1b[F?\r", "asked, sent").press("q").end()
    assert world.load()[0].questions[0]["question"] == "About step 1: which tap?"


def test_ctrl_c_in_a_text_only_ends_the_text(world):  # noqa: F811
    with_commands(world, "true")
    play = Play(world).until("read").do("\r", "q back", "a", "Your question", "Whi\x03", "Enter run")
    assert leave(play) == 0 and not world.load()[0].questions


def shown(world):  # noqa: F811
    app = lane.Shown(world.store, 80)
    app.take(world.store.load(), keep=False)
    app.fresh = True
    return app


def every_page(world):  # noqa: F811
    """Every page, in the states that change its keys."""
    with_commands(world, "true", "false", LONG, key="steps", check="true")
    with_commands(world, "true", key="far", where={"host": "garden-pi", "directory": "-"})
    world.add(key="words", action=None, steps=[{"say": "Look."}])
    world.add(key="reviewed")
    decision(world, key="which")
    session(world)
    app = shown(world)
    by = {e.key: e for e in app.entries}
    views = [pages.view_for(app, e) for e in app.entries]
    for good, at in ((True, 0), (False, 1), (True, 3), (False, 3)):
        view = pages.view_for(app, by["steps"])
        view.state["at"] = at
        view.result = {"code": 0 if good else 1, "output": "x", "good": good, "failed": "" if good else "exit status 1", "took": 0}
        views.append(view)
    copied = pages.view_for(app, by["far"])
    copied.copy()
    done = pages.view_for(app, by["steps"])
    done.state["done"] = [1]
    settled = pages.view_for(app, by["steps"])
    settled.verdict = pages.settled.Verdict(settled="it is merged")
    action = pages.view_for(app, by["reviewed"])
    action.plan = world.library.prepare(by["reviewed"].action)
    failed = pages.view_for(app, by["reviewed"])
    failed.result = "The command ended with an error."
    chosen = pages.view_for(app, by["which"])
    chosen.chosen = 1
    others = pages.Others(app)
    others.away, others.chosen = [(by["words"], "Settled")], 1
    steps = pages.view_for(app, by["steps"])
    views += [copied, done, settled, action, failed, chosen, others, pages.Later(app, by["words"]), pages.NotMine(app, by["words"]),
              pages.HowFar(app, steps), pages.Details(app, by["words"], []), pages.Help(app, {"q"}),
              pages.Report(app, by["steps"], "Step 1 failed", "out", "step 1 went wrong", again="run again", go_on="next step all the same"),
              pages.Report(app, by["steps"], "", "Which?", "your question")]
    return app, views


def test_a_key_means_the_same_on_every_page(world):  # noqa: F811
    app, views = every_page(world)
    offered = {type(v).__name__: [*v.keys(), *v.more()] for v in views}
    assert len(offered) == 11, offered.keys()
    for name, keys in [*((type(v).__name__, [*v.page().keys, *v.more()]) for v in views), ("list", app.list_page().keys)]:
        assert keys[-1][0] == "q" or ("q", "back") in keys
        for key, label in keys:
            if re.fullmatch(r"\d(-\d)?", key):
                assert label in ("select", "choose"), (name, key, label)
                continue
            assert key in pages.KEYS and key not in pages.OLD and key not in pages.GONE, (name, key)
            assert key == "Enter" or label in pages.WORDS[key], (name, key, label)
    for view in views:
        for key, _ in [*view.keys(), *view.more()]:
            if key in pages.ACTS:
                assert callable(getattr(view, pages.ACTS[key], None)), (type(view).__name__, key)
    assert set(pages.ACTS) <= set(pages.KEYS) and set(pages.WORDS) | {"Enter", "1-9"} == set(pages.KEYS)


@pytest.mark.parametrize("size", [*SIZES, (12, 40), (5, 30)])
def test_every_page_is_exactly_the_window(world, size):  # noqa: F811
    app, views = every_page(world)
    drawn = []
    app.term.__class__ = type("Window", (lane.Paper,), {
        "size": property(lambda self: os.terminal_size((size[1], size[0]))),
        "draw": lambda self, rows, cursor=None: drawn.append(rows)})
    app.term.simple = False
    for view in views:
        for message in ("", "A message that is so long that it needs more than one row of the window. " * 2):
            view.message = message
            page = view.page()
            app.paint(page, view.pager)
            rows = drawn[-1]
            assert len(rows) <= max(size[0], len(rows) if size[0] < 12 else 0), type(view).__name__
            if size[0] >= 12:
                assert len(rows) == size[0] and str(rows[-1]).endswith("q back"), type(view).__name__
            assert all(text.cells(str(row)) <= size[1] for row in rows), type(view).__name__


def test_every_page_fits_for_an_agent_too(world, capsys):  # noqa: F811
    every_page(world)
    capsys.readouterr()
    for key in ("steps", "far", "words", "reviewed", "which", "plan-garden"):
        assert world.main("view", key) == 0 and f"Name: {key}" in capsys.readouterr().out


def test_help_names_every_key(world):  # noqa: F811
    with_commands(world, "true")
    play = Play(world, size=(45, 90)).until("read").do("?", "All keys")
    for key, told in pages.KEYS.items():
        assert " ".join(f"{key} {told}".split()) in " ".join(play.screen.text.split())
    leave(play)


# Ten seconds

def test_an_act_is_sent_after_its_time_and_not_before(world, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setattr(screen, "HOLD", 3.0)
    with_commands(world, "true")
    log = tmp_path / "writes"
    play = Play(world, before=lambda: writes(world, log)).until("read").do("z", "When", "1", "u takes it back")
    assert not log.exists()
    play.until("Nothing for you.", gone=["takes it back"])
    assert log.read_text() == "defer\n"
    play.do("u", "Open again: Water the herb bed").press("q").end()
    assert "Open again: Water the herb bed." in play.screen.text and "Recorded" not in play.screen.text


def writes(world, log):  # noqa: F811
    """In the child: note every write that the server gets, so that a killed program has a witness."""
    real = world.store.invoke

    def invoke(operation, arguments):
        if operation not in ("list", "get", "events", "attention"):
            with log.open("a") as out:
                out.write(operation + "\n")
        return real(operation, arguments)

    world.store.invoke = invoke


def test_undo_keeps_it_from_the_server(world, tmp_path):  # noqa: F811
    decision(world)
    log = tmp_path / "writes"
    play = Play(world, before=lambda: writes(world, log)).until("read").do("\r", "1-3 select", "2", "record", "\r", "u takes it back")
    play.do("u", ("Taken back. Nothing was recorded", "1 for you", "> 1 Water the herb bed"), "u", "Nothing to take back")
    assert play.press("q").end() == 0
    assert not log.exists() and ending(world)["state"] == "open"


@pytest.mark.parametrize("number, code", [(signal.SIGKILL, -9), (signal.SIGTERM, 143), (signal.SIGHUP, 129), (signal.SIGINT, 130)])
def test_a_program_that_is_ended_records_nothing(world, tmp_path, number, code):  # noqa: F811
    with_commands(world, "true")
    log = tmp_path / "writes"
    play = Play(world, before=lambda: writes(world, log)).until("read").do("z", "When", "1", "u takes it back")
    assert play.kill(number) == code
    assert not log.exists()
    if number != signal.SIGKILL:
        assert "Not recorded, because the list was stopped: Water the herb bed" in " ".join(play.screen.text.split())
        assert not play.screen.modes["1049"] and play.screen.modes["25"] and play.screen.modes["7"] and not play.screen.modes["2004"]
    Play(world).until("read", "1 for you").press("q").end()


@pytest.mark.parametrize("ending_key", ["q", "\x03", "TERM", "HUP", "error"])
def test_the_terminal_is_given_back_as_it_was(world, tmp_path, ending_key):  # noqa: F811
    with_commands(world, "true")
    result = tmp_path / "tty"

    def before():
        was, real = termios.tcgetattr(0), world.main

        def main(*argv):
            try:
                return real(*argv)
            finally:
                result.write_text(str(termios.tcgetattr(0) == was))

        world.main = main
        if ending_key == "error":
            screen.App.list_key = lambda self, key: 1 / 0

    play = Play(world, before=before).until("read", "q quit")
    assert play.screen.modes["1049"] and not play.screen.modes["25"]
    if ending_key in ("TERM", "HUP"):
        os.kill(play.pid, getattr(signal, "SIG" + ending_key))
    else:
        play.press("x" if ending_key == "error" else ending_key)
    play.wait()
    assert result.read_text() == "True"
    assert play.screen.modes == {"7": True, "25": True, "1049": False, "2004": False}


def test_a_new_answer_does_not_undo_what_the_user_did(world):  # noqa: F811
    decision(world)
    app = screen.App(world.store, world.library)
    app.refresh()
    (entry,) = app.entries
    world.store.ask(world.load()[0], "Which pot?")
    world.store.record(entry, lambda e: world.store.done(e, "Decision: Mint", by_user=True))
    assert ending(world)["note"] == "Decision: Mint"


def busy_author(world):  # noqa: F811
    """Before every write of the user the revision changes, as with the notes of an agent that writes an answer."""
    real = world.store.invoke
    noted = set()

    def invoke(operation, arguments):
        key = (operation, arguments.get("step_id"), arguments.get("status"))
        if operation not in ("list", "get", "events", "attention") and key not in noted:
            noted.add(key)
            row = world.owner.requests[arguments["request_id"]]
            world.owner._bump(row, "revised", {"changed_steps": []})
        return real(operation, arguments)

    world.store.invoke = invoke


@pytest.mark.parametrize("act, holds", [
    (lambda s, e: s.done(e, "Done.", by_user=True), lambda w: ending(w)["state"] == "done"),
    (lambda s, e: s.later(e, text.stamp(text.now() + support.timedelta(days=2))), lambda w: w.load()[0].later),
    (lambda s, e: s.ask(e, "Which?"), lambda w: w.load()[0].questions[-1]["question"] == "Which?"),
    (lambda s, e: s.partly(e, "The rest"), lambda w: "The rest" in w.load()[0].left["note"]),
    (lambda s, e: s.delegate(e, person=False), lambda w: w.load()[0].delegated),
    (lambda s, e: s.close_for_good(e, "Too wet"), lambda w: ending(w)["note"] == "Too wet"),
    (lambda s, e: s.begin(e), lambda w: w.load()[0].started),
    (lambda s, e: (s.start(e), s.failed(e, "No water")), lambda w: w.load()[0].failed["note"] == "No water")])
def test_notes_of_an_answering_agent_never_stop_the_user(world, act, holds):  # noqa: F811
    with_commands(world, "true")
    world.store.ask(world.load()[0], "Earlier?")
    (entry,) = world.load()
    busy_author(world)
    world.store.record(entry, lambda e: act(world.store, e))
    assert holds(world)


def test_a_failure_is_recorded_although_a_note_came_while_it_ran(world):  # noqa: F811
    world.add()
    (world.bed / "no-water").touch()
    play = Play(world, before=lambda: busy_author(world)).until("read").do("\r", "Enter run", "\r", "It did not work")
    leave(play)
    assert "error (code 4)" in world.load()[0].failed["note"] and "could not be recorded" not in play.seen


@pytest.mark.parametrize("kind", ["step", "action", "session"])
def test_what_is_held_is_sent_before_anything_runs(world, tmp_path, kind):  # noqa: F811
    """While a command has the terminal, nothing else is done here, and closing the window would lose the act."""
    decision(world, key="which", title="Which herb")
    ran, log = tmp_path / "ran", tmp_path / "writes"
    if kind == "action":
        script = world.checkout / "scripts" / "bed.py"
        script.write_text(script.read_text().replace('print(f"watering', f'open({str(ran)!r}, "w"); import time; time.sleep(30); print(f"watering'))
        support.push(world.checkout)
        world.add(key="slow", title="Slow thing")
    elif kind == "session":
        session(world, title="Slow thing", open=f"touch {ran}; sleep 30")
    else:
        with_commands(world, f"touch {ran}; sleep 30", key="slow", title="Slow thing")
    number = {e.title: str(n) for n, e in enumerate(sorted(world.load(), key=lambda e: e.kind == "session"), 1)}
    play = Play(world, before=lambda: writes(world, log)).until("read").do(number["Which herb"], "1-3 select", "2", "record", "\r", "decided")
    play.do(number["Slow thing"], ("Slow thing", "Enter open it" if kind == "session" else "Enter run")).press("\r")
    end = time.monotonic() + 20
    while not ran.exists() and time.monotonic() < end:
        play.read(0.1)
    assert ran.exists() and "report-performed" in log.read_text()
    play.hang_up()
    assert ending(world, "which")["note"] == "Decision: Mint"


def test_an_author_cannot_take_what_the_user_took_back(world, tmp_path):  # noqa: F811
    with_commands(world, "true")
    world.store.delegate(world.load()[0], person=False)
    agent = Store(world.owner, state_dir=tmp_path / "agent")
    (stale,) = agent.load().entries
    world.store.take_back(world.store.load().entries[0])
    with pytest.raises(StoreError):
        agent.take(stale, "I use mint")
    assert ending(world)["state"] == "open" and len(world.store.load().waiting) == 1


@pytest.mark.parametrize("left", [True, False])
def test_an_act_is_refused_if_who_may_act_changed(world, tmp_path, left):  # noqa: F811
    with_commands(world, "true")
    (entry,) = world.load()
    if left:
        world.store.delegate(entry, person=False)
        entry = world.store.load().entries[0]
        world.store.take_back(world.store.load().entries[0])
    else:
        world.store.delegate(world.load()[0], person=False)
    before = recorded(world)
    with pytest.raises(StoreError, match="changed"):
        world.store.record(entry, lambda e: world.store.done(e, "Done.", by_user=True))
    assert recorded(world) == before


def test_an_agent_does_not_repeat_what_was_refused(world):  # noqa: F811
    with_commands(world, "true")
    (entry,) = world.load()
    world.store.ask(world.load()[0], "Which tap?")
    with pytest.raises(StoreError, match="revision-conflict"):
        world.store.withdraw(entry, "Not needed")
    assert ending(world)["state"] == "open"


def test_a_server_that_takes_too_long_is_not_told_as_recorded(world, monkeypatch):  # noqa: F811
    decision(world)
    app = screen.App(world.store, world.library)
    app.refresh()
    gate, over = screen.threading.Event(), []
    real_done = world.store.done
    world.store.done = lambda e, note, **over: (gate.wait(20), real_done(e, note, **over))
    app.hold(app.entries[0], "decided", "done", note="Decision: Mint")
    act, real = app.acts[0], app.acts[0].over.wait
    app._send(act)
    while not world.store.outbox.read():
        time.sleep(0.01)
    monkeypatch.setattr(act.over, "wait", lambda seconds=None: over.append(seconds) or False)
    app.send_now(app.acts)
    assert over == [60] and app.acts == [] and app.visible() == [] and app.news == []
    assert app.farewell == ["Kept here, sent when the server answers: Water the herb bed: decided."]
    gate.set()
    assert real(20)
    app.tick()
    assert not any(told.startswith("Recorded") for told in app.farewell)


def test_nothing_is_recorded_on_an_entry_that_became_another_task(world):  # noqa: F811
    decision(world)
    app = screen.App(world.store, world.library)
    app.refresh()
    (entry,) = app.entries
    decision(world, title="Which tree")
    app.hold(entry, "decided", "done", note="Decision: Mint")
    app.send_now(app.acts)
    assert ending(world)["state"] == "open" and "NOT RECORDED" in app.news[0] and "changed since you read it" in app.news[0]


def test_an_act_that_the_server_did_not_get_is_told(world):  # noqa: F811
    with_commands(world, "true")
    app = screen.App(world.store, world.library)
    app.refresh()
    (entry,) = app.entries
    world.owner.down = True
    world.store.outbox.put = lambda row: False  # a full disk: then it cannot be kept
    app.hold(entry, "not now", "later", until=text.stamp(text.now()))
    assert app.visible() == []
    app.send_now(app.acts)
    assert app.visible() == [entry] and "may or may not have been recorded" in app.news[0]


def test_a_second_act_sends_the_first_one(world):  # noqa: F811
    with_commands(world, "true")
    app = screen.App(world.store, world.library)
    app.refresh()
    (entry,) = app.entries
    app.hold(entry, "asked", "ask", question="Which?", leaves=False)
    assert app.visible() == [entry] and not world.load()[0].questions
    app.hold(entry, "done", "done", note="Done.")
    assert world.load()[0].questions and len(app.acts) == 1
    app.send_now(app.acts)
    assert ending(world)["state"] == "done"


# The first page

def slow(world, seconds):  # noqa: F811
    real = world.store.invoke

    def invoke(operation, arguments):
        time.sleep(seconds)
        return real(operation, arguments)

    world.store.invoke = invoke


def test_the_copy_is_shown_at_once_with_its_age_and_then_the_server_counts(world):  # noqa: F811
    with_commands(world, "true", key="old", title="An old thing")
    with_commands(world, "true", key="gone", title="A thing that is gone")
    Play(world).until("read", "2 for you").press("q").end()
    with_commands(world, "true", key="new", title="A new thing")
    entry = next(e for e in world.load() if e.key == "gone")
    world.store.done(entry, "Done.", by_user=True)
    play = Play(world, before=lambda: slow(world, 0.7)).until("copy from", "loading...", "An old thing", "A thing that is gone")
    play.until("A new thing", "2 for you", gone=["copy from", "that is gone"])
    assert play.press("q").end() == 0


def test_a_list_that_was_touched_keeps_its_numbers(world):  # noqa: F811
    for n in (1, 2):
        with_commands(world, "true", key=f"thing-{n}", title=f"Thing {n}")
    Play(world).until("read").press("q").end()
    order = [e.title for e in world.load()]
    with_commands(world, "true", key="urgent", title="Urgent", by="2020-01-01")
    assert world.load()[0].key == "urgent"
    play = Play(world, before=lambda: slow(world, 0.7)).until("copy from", f"1 {order[0]}", f"2 {order[1]}").press("j")
    play.until("3 Urgent", f"1 {order[0]}", f"> 2 {order[1]}")
    assert play.press("q").end() == 0


def test_without_the_server_the_copy_stays_and_the_status_says_so(world):  # noqa: F811
    with_commands(world, "tap --open")
    Play(world).until("read").press("q").end()
    world.owner.down = True
    play = Play(world).until("NOT REACHED, read", "Water the herb bed").do("\r", "tap --open", "q", "q quit")
    assert play.press("q").end() == 3


def test_what_an_entry_says_is_read_again_before_its_command_runs(world):  # noqa: F811
    mark = world.bed / "ran"
    with_commands(world, f"touch {mark}")

    def before():
        real = Store.reload

        def reload(self, entry):
            now = real(self, entry)
            now.steps = [{**now.steps[0], "run": "echo another"}]
            return now
        Store.reload = reload

    play = Play(world, before=before).until("read").do("\r", "Enter run", "\r", "This entry changed since you read it")
    leave(play)
    assert not mark.exists()


def test_an_older_copy_without_the_raw_rows_is_no_obstacle(world):  # noqa: F811
    with_commands(world, "true")
    Play(world).until("read").press("q").end()
    for path in (world.bed.parent / "state").glob("*.json"):
        doc = json.loads(path.read_text())
        if isinstance(doc, dict) and "raw" in doc:
            del doc["raw"]
            path.write_text(json.dumps(doc))
    assert world.store.copied() is None
    assert Play(world).until("read", "1 for you").press("q").end() == 0


def test_a_field_moves_and_folds():
    typed = frame.Field("Words", "ab cd", paste=True)
    for key in ("home", "right", "delete", "X", "end", "!"):
        typed.press(key, None)
    assert typed.value == "aX cd!"
    rows, row, column = typed.rows(30, 5)
    assert rows[1:] == ["> aX cd!"] and (row, column) == (1, 8)


# No accident: a key that is held down, a paste, an old page, a server that is gone

def real_pauses(monkeypatch):
    monkeypatch.setattr(screen, "SOON", 0.5)


def held(play, seconds, key="\r"):
    """A key that is held down: once, after a moment again, and then 30 times a second."""
    play.press(key).read(0.6)
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        play.press(key).read(0.033)


def test_enter_held_down_runs_and_records_nothing(world, tmp_path, monkeypatch):  # noqa: F811
    real_pauses(monkeypatch)
    mark, log = world.bed / "ran", tmp_path / "writes"
    for n in range(4):
        with_commands(world, f"touch {mark}", key=f"entry-{n}")
    play = Play(world, before=lambda: writes(world, log)).until("read", "4 for you")
    held(play, 4)
    play.until("That was quick", "Enter run")
    assert not mark.exists() and not log.exists()
    time.sleep(0.7)
    play.do("\r", "Enter it worked")  # one Enter after a pause counts
    assert mark.exists()
    time.sleep(0.7)
    held(play, 2)  # its first press says that it worked; the next page takes none of the others
    play.until("That was quick", "Enter run")
    mark.unlink()
    time.sleep(0.7)
    play.press("\x1b").until("3 for you").press("q").end()
    assert log.read_text().count("perform") <= 1 and not mark.exists()
    assert sum(ending(world, f"entry-{n}")["state"] == "done" for n in range(4)) == 1


def test_three_slow_enters_do_not_record_a_command_that_was_only_copied(world, tmp_path, monkeypatch):  # noqa: F811
    real_pauses(monkeypatch)
    log = tmp_path / "writes"
    with_commands(world, "true", where={"host": "garden-pi", "directory": "-"})
    play = Play(world, before=lambda: writes(world, log)).until("read")
    for words in ("Enter copy", "d it worked: done", "Enter does not record it"):
        play.press("\r").until(words)
        time.sleep(0.8)
    assert not log.exists() and "Enter" not in play.screen.rows[-1]
    play.do("d", "u takes it back").press("q").end()
    assert ending(world)["state"] == "done"


def test_a_paste_with_enter_behind_it_sends_nothing(world, tmp_path, monkeypatch):  # noqa: F811
    real_pauses(monkeypatch)
    mark, log = world.bed / "ran", tmp_path / "writes"
    with_commands(world, f"touch {mark}")
    play = Play(world, before=lambda: writes(world, log)).until("read").do("\r", "Enter run")
    time.sleep(0.7)
    play.do("\x1b[200~some words\r\x1b[201~\r", "That was quick")
    play.do("a", "Your question", "\x1b[200~Which tap?\x1b[201~\r", ("Which tap?", "That was quick"))
    time.sleep(0.7)
    assert not mark.exists() and not log.exists()
    play.do("\r", "asked, sent").press("q").end()
    assert next(iter(world.load())).questions[-1]["question"].endswith("Which tap?")


# The author changes an entry that is open

PIN = {"say": "Read the pin.", "run": "echo pin 4711", "gives": {"name": "PIN", "pattern": "pin (.*)"}}
OPEN = {"say": "Open the tap.", "run": 'echo "with $PIN" >> opened; echo went dry; exit 3'}
LAST = {"say": "Look at the bed.", "run": "echo wet >> looked"}
CHANGED = "The steps have changed since you opened this page."


def steps(world, *given):  # noqa: F811
    world.store.put(entries.from_input(support.entry(action=None, steps=list(given), where={"host": "-", "directory": str(world.bed)})))


def meanwhile(world, tmp_path, monkeypatch, *acts):  # noqa: F811
    """What its author does while the program is open: `play.now()` starts the next of these acts."""
    monkeypatch.setattr(screen, "AGAIN", 0.3)
    flags = [tmp_path / f"act-{n}" for n in range(len(acts))]

    def before():
        def work():
            for flag, act in zip(flags, acts):
                while not flag.exists():
                    time.sleep(0.02)
                act()
        threading.Thread(target=work, daemon=True).start()

    play, left = Play(world, size=(30, 90), before=before).until("read"), iter(flags)

    def now():
        play.fresh = False
        next(left).touch()
        return play
    play.now = now
    return play


def works(play, number, total=3):
    """Run this step here and say that it worked."""
    return play.until(f"step {number} of {total}", "Enter run").do("\r", "Enter it worked").press("\r")


def out(play):
    return play.press("q").until("q quit").press("q").end()


def test_a_failure_stays_on_the_page_and_can_be_told_after_a_change(world, tmp_path, monkeypatch):  # noqa: F811
    steps(world, PIN, OPEN, LAST)
    new = {"say": "Open it by hand.", "run": "touch by-hand"}
    play = meanwhile(world, tmp_path, monkeypatch, lambda: steps(world, PIN, new, LAST))
    works(play.press("\r"), 1).until("step 2 of 3").do("\r", ("It went wrong: exit status 3", "Enter tell its author"))
    play.now().until(CHANGED, "What the command printed leaves the page then.", "It went wrong: exit status 3", "| went dry", "Enter tell its author", "v show the new version")
    assert "Open it by hand." not in play.screen.text and "by-hand" not in play.seen
    for key in "rnpdc":
        play.do(key, "This version is out of date")
    assert (world.bed / "opened").read_text() == "with 4711\n"
    play.do("\r", ("Step 2 of 3 failed: exit status 3", "This was before you changed it. The step said: Open the tap.", "went dry", "Enter send"),
            "\r", "reported, sent")
    assert out_of_list(play) == 0
    (entry,) = world.load()
    told = entry.open_question["question"]
    assert told.startswith("Step 2 of 3 failed: exit status 3\nThis was before you changed it. The step said: Open the tap.\n$ echo")
    assert "went dry" in told and not (world.bed / "by-hand").exists()
    play = Play(world, size=(30, 90)).until("read").do("o", "With agents", "1", "Enter open", "\r", ("Step 1 is kept, step 2 is new.", "Open it by hand.", "step 2 of 3"))
    play.kill()


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("replaced", [False, True])
def test_a_change_of_a_later_step_keeps_what_is_done_and_its_value(world, tmp_path, monkeypatch, restart, replaced):  # noqa: F811
    use = {"say": "Use it.", "run": 'echo "$PIN" >> used'}
    steps(world, PIN, use, LAST)
    if replaced:  # after an attempt that failed, a change makes a new request
        entry = world.load()[0]
        world.store.failed(entry, "It was dry.")
    new = {"say": "Look at the pin.", "run": 'echo "new $PIN" >> looked'}
    play = meanwhile(world, tmp_path, monkeypatch, lambda: steps(world, PIN, use, new))
    works(play.press("\r"), 1).until("step 2 of 3", 'echo "4711"')
    play.now().until(CHANGED, "step 2 of 3", 'echo "4711"')
    play.do("\r", "This version is out of date")
    assert not (world.bed / "used").exists()
    if restart:
        assert out(play) == 0
        play = Play(world, size=(30, 90)).until("read").press("\r")
    else:
        play.do("v", "This is the new version.")
    play.until("Step 1 is kept, step 3 is new.", "step 2 of 3", 'echo "4711"')
    works(play, 2).until("step 3 of 3", 'echo "new 4711"')
    assert (world.bed / "used").read_text() == "4711\n"
    play.do("\r", "Enter it worked: done", "\r", "done, sent").press("q").end()
    assert len(world.store.generations("water-the-herbs")) == 1 + replaced
    assert ending(world)["state"] == "done" and (world.bed / "looked").read_text() == "new 4711\n"


def test_a_value_that_looks_like_a_secret_is_kept_for_the_new_version_but_not_on_disk(world, tmp_path, monkeypatch):  # noqa: F811
    give = {"say": "Read it.", "run": "echo key ghp_" + "a1B2" * 9, "gives": {"name": "KEY", "pattern": "key (.*)"}}
    use = {"say": "Use it.", "run": 'printf %s "$KEY" | wc -c'}
    steps(world, give, use, LAST)
    play = meanwhile(world, tmp_path, monkeypatch, lambda: steps(world, give, use, {**LAST, "say": "Look at the left bed."}))
    works(play.press("\r"), 1).until("step 2 of 3")
    play.now().until(CHANGED).do("v", ("Step 1 is kept, step 3 is new.", "step 2 of 3", "Enter run"))
    assert "a1B2a1B2" not in "".join(p.read_text() for p in world.store.state_dir.glob("steps-*"))
    play.kill()


def gives(say, value):
    return {"say": say, "run": f"echo id {value}", "gives": {"name": "ID", "pattern": "id (.*)"}}


@pytest.mark.parametrize("restart", [False, True])
def test_a_value_that_a_changed_step_printed_is_not_used_again(world, tmp_path, monkeypatch, restart):  # noqa: F811
    use = {"say": "Use it.", "run": 'echo "$ID" >> used'}
    steps(world, gives("One.", "first"), gives("Two.", "second"), use)
    play = meanwhile(world, tmp_path, monkeypatch, lambda: steps(world, gives("One.", "first"), {"say": "Another two.", "run": "true"}, use))
    works(works(play.press("\r"), 1), 2).until("step 3 of 3", 'echo "second"')
    play.now().until(CHANGED)
    if restart:
        assert out(play) == 0
        play = Play(world, size=(30, 90)).until("read").press("\r")
    else:
        play.press("v")
    works(play.until("Step 1 is kept, step 2 is new."), 2)
    play.until("step 3 of 3", 'echo "$ID"', "Step 1 has to be run again for it", "Enter fill in the value")
    assert 'echo "second"' not in play.screen.text and not (world.bed / "used").exists()
    play.do("p", "step 2 of 3", "p", "step 1 of 3", "r", "| $ID = first", "\r", ("step 3 of 3", 'echo "first"', "Enter run")).kill()


def test_a_value_in_memory_of_a_changed_step_does_not_come_back(world, tmp_path, monkeypatch):  # noqa: F811
    one, two = "ghp_" + "a1B2" * 9, "ghp_" + "c3D4" * 9  # not written to disk
    use = {"say": "Use it.", "run": 'printf %s "$ID" | wc -c'}
    steps(world, gives("One.", one), gives("Two.", two), use)
    play = meanwhile(world, tmp_path, monkeypatch, lambda: steps(world, gives("One.", one), {"say": "Another two.", "run": "true"}, use))
    works(works(play.press("\r"), 1), 2).until("step 3 of 3", "Enter run")
    play.now().until(CHANGED).press("v")
    works(play, 2).until("step 3 of 3", "Step 1 has to be run again for it", "Enter fill in the value").kill()


@pytest.mark.parametrize("where", [{"host": "garden-pi", "directory": "-"}, {"host": "-", "directory": "/"}])
def test_nothing_is_done_yet_in_another_place(world, tmp_path, monkeypatch, where):  # noqa: F811
    given = [PIN, {"say": "Use it.", "run": 'echo "$PIN" >> used'}, LAST]
    steps(world, *given)

    def moved():
        world.store.put(entries.from_input(support.entry(action=None, steps=given, where=where)))
    play = meanwhile(world, tmp_path, monkeypatch, moved)
    works(play.press("\r"), 1).until("step 2 of 3", 'echo "4711"')
    play.now().until("Its author has changed this entry", "step 2 of 3")
    play.do("v", ("It belongs in another place now, so every step is open again.", "step 1 of 3")).kill()
    state = world.store.walk(world.load()[0])  # the parent's server still has the old place
    assert state["done"] == [1]
    moved()
    state = world.store.walk(world.load()[0])
    assert (state["at"], state["done"], state["values"]) == (0, [], {})


def test_what_an_old_check_said_does_not_count_for_a_new_one(world, tmp_path, monkeypatch):  # noqa: F811
    def checked(check):
        world.store.put(entries.from_input(support.entry(action=None, steps=[LAST], check=check, where={"host": "-", "directory": str(world.bed)})))
    checked("echo old")
    play = meanwhile(world, tmp_path, monkeypatch, lambda: checked("echo new; false"))
    play.do("\r", "Enter run", "\r", "Enter it worked", "\r", ("the check", "echo old"), "\r", "Enter it worked: done")
    play.now().until("Its author has changed this entry")
    play.do("v", ("echo new", "Enter run"), "\r", "It went wrong: exit status 1").kill()


def test_a_change_of_a_step_that_was_done_opens_it_and_what_follows(world, tmp_path, monkeypatch):  # noqa: F811
    use = {"say": "Use it.", "run": 'echo "$PIN" >> used'}
    steps(world, PIN, use, LAST)
    play = meanwhile(world, tmp_path, monkeypatch, lambda: steps(world, PIN, {**use, "run": 'echo "again $PIN" >> used'}, LAST))
    works(works(play.press("\r"), 1), 2).until("step 3 of 3")
    play.now().until(CHANGED, "step 3 of 3")
    play.do("v", ("Step 1 is kept, step 2 is new. You had done step 2; it is open again.", "step 2 of 3", 'echo "again 4711"', "Enter run"))
    assert not (world.bed / "looked").exists() and (world.bed / "used").read_text() == "4711\n"
    play.kill()


def test_a_change_after_an_answer_leaves_the_answer_on_the_page(world, tmp_path, monkeypatch):  # noqa: F811
    use = {"say": "Use it.", "run": "echo used"}
    steps(world, PIN, use, LAST)
    world.store.ask(world.load()[0], "Which tap?")
    new = {"say": "Look at the left bed.", "run": "echo left"}
    play = meanwhile(world, tmp_path, monkeypatch, lambda: world.store.answer(world.store.load().entries[0], "The left one."),
                     lambda: steps(world, PIN, use, new))
    play.do("o", "With agents", "1", "Enter open")
    works(play.press("\r"), 1).until("No answer yet", "step 2 of 3")
    play.now().until("There is a new answer", "| The left one.", "Enter run")
    play.now().until(CHANGED, "| The left one.", "Which tap?", "step 2 of 3")
    play.do("\r", "This version is out of date", "v", ("Step 1 is kept, step 3 is new.", "step 2 of 3", "Enter run"))
    assert "used" not in play.seen.replace("echo used", "")
    play.kill()


def test_a_change_while_the_user_types_keeps_the_words(world, tmp_path, monkeypatch):  # noqa: F811
    steps(world, PIN, OPEN, LAST)
    play = meanwhile(world, tmp_path, monkeypatch, lambda: steps(world, PIN, {**OPEN, "say": "Open the left tap."}, LAST))
    works(play.press("\r"), 1).until("step 2 of 3").do("a", "Your question", "Which of the", "> Which of the")
    play.now()
    time.sleep(1.2)
    play.do(" two taps", "> Which of the two taps", "\r", (CHANGED, "Your words are kept", "step 2 of 3"))
    play.do("a", "This version is out of date", "v", ("Step 1 is kept, step 2 is new.", "Open the left tap."))
    play.do("a", "Which of the two taps", "\r", "asked, sent")
    assert out_of_list(play) == 0
    (entry,) = world.load()
    assert len(entry.questions) == 1 and entry.questions[0]["question"].endswith("Which of the two taps")


def test_a_failure_that_is_being_told_while_the_entry_changes_still_arrives(world, tmp_path, monkeypatch):  # noqa: F811
    steps(world, {**OPEN, "run": "echo went dry; exit 3"})
    play = meanwhile(world, tmp_path, monkeypatch, lambda: steps(world, LAST))
    play.do("\r", "Enter run", "\r", "Enter tell its author", "\r", ("Enter send", "r run again"))
    play.now().until(CHANGED, "This was before you changed it.", "Enter send", "v show the new version", gone=("run again",))
    play.do("x", "Your words", "It was dry.", "> It was dry.", "\r", "Remark: It was dry.", "\r", "reported, sent")
    assert out_of_list(play) == 0
    assert "Remark: It was dry.\nThis was before you changed it." in world.load()[0].open_question["question"]


def out_of_list(play):
    return play.press("q").end()


def test_an_open_page_does_not_copy_what_its_author_has_changed(world, tmp_path):  # noqa: F811
    where, flag = {"host": "garden-pi", "directory": "-"}, tmp_path / "changed"
    with_commands(world, "tap --old", where=where)

    def before():
        real = world.store.reload

        def reload(entry):
            if flag.exists():
                flag.unlink()
                with_commands(world, "tap --new", where=where)
            return real(entry)

        world.store.reload = reload

    play = Play(world, before=before).until("read").do("\r", ("tap --old", "Enter copy"))
    flag.touch()
    play.do("c", ("since you opened this page", "tap --old", "Nothing was run, copied or recorded.", "v show the new version"))
    play.do("c", "This version is out of date")
    assert play.screen.clipboard == []
    play.do("v", ("This is the new version.", "tap --new"))
    play.do("c", "Copied")
    assert len(play.screen.clipboard) == 1
    play.press("q").until("q quit").press("q").end()
    assert ending(world)["state"] == "open"


@pytest.mark.parametrize("key, field", [("a", "Your question"), ("x", "What went wrong?")])
def test_words_that_did_not_arrive_are_offered_again(world, tmp_path, monkeypatch, key, field):  # noqa: F811
    monkeypatch.setattr(screen, "HOLD", 0.2)
    down = tmp_path / "down"
    with_commands(world, "true")

    def before():
        real = world.store.ask

        def ask(entry, question):
            if down.exists():
                raise StoreError("refused", "not today")
            return real(entry, question)

        world.store.ask = ask

    down.touch()
    play = Play(world, before=before).until("read").do("\r", "Enter run", key, field, "The tap drips\r", ("NOT RECORDED", "a offers them again"))
    down.unlink()
    play.do("\r", "Enter run", "a", "The tap drips")
    if key == "x":
        play.do("\r", "Enter send") if "Enter send" not in play.screen.text else None
    play.press("\r").until("q quit", gone=["Enter send", "Enter run"]).press("q").end()
    (question,) = next(iter(world.load())).questions
    assert "The tap drips" in question["question"] and question["question"].count("About step") == (key == "a")


def test_words_that_never_arrive_are_kept_on_disk(world):  # noqa: F811
    with_commands(world, "true")

    def before():
        def ask(entry, question):
            raise Unreachable("unreachable", "no answer")
        world.store.ask = ask

    play = Play(world, before=before).until("read").do("\r", "Enter run", "a", "Your question", "Which tap?\r", "asked, sent").press("q")
    play.end()
    assert "Kept here, sent when the server answers" in play.screen.text and "Which tap?" in world.store.outbox.path.read_text()


def test_o_shows_what_the_user_finished(world):  # noqa: F811
    with_commands(world, "true")
    decision(world, key="which", title="Pick a herb")
    world.store.done(next(e for e in world.load() if e.key != "which"), "Done by hand.", by_user=True)
    play = Play(world).until("read", "1 for you").do("o", ("Finished by you in the last 7 days", "Water the herb bed", "Done by hand."))
    play.press("q").until("q quit").press("q").end()


@pytest.mark.parametrize("key", ["d", "h", "r", "n", "\r"])
def test_no_key_that_runs_or_records_counts_too_soon(world, tmp_path, monkeypatch, key):  # noqa: F811
    """Right after a copy or a run; `h` is an old name of `d`."""
    real_pauses(monkeypatch)
    count, log = world.bed / "count", tmp_path / "writes"
    with_commands(world, f"echo x >> {count}")
    play = Play(world, before=lambda: writes(world, log)).until("read").do("\r", "Enter run")
    if key in "dh":
        play.do("c", "d it worked")
    else:
        time.sleep(0.7)
        play.do("\r", "Enter it worked")
    ran = count.read_text() if count.exists() else ""
    time.sleep(0.7)
    play.press("i").until("q back", gone=["a ask"]).press("q").until("a ask")
    os.write(play.fd, key.encode())
    play.until("That was quick")
    assert not log.exists() and (count.read_text() if count.exists() else "") == ran
    time.sleep(0.7)
    play.press(key).until("r run again" if key == "r" else "u takes it back", gone=["That was quick"])
    if key == "r":
        play.press("q").until("q quit")
    play.press("q").end()
    assert ending(world)["state"] == ("open" if key == "r" else "done")
    assert count.exists() and count.read_text() != ran if key == "r" else True


def test_the_guard_knows_every_key_that_runs_or_records(world):  # noqa: F811
    """An old key is guarded like the one that it stands for."""
    with_commands(world, "true")
    app = screen.App(world.store, world.library)
    app.refresh()
    app.meant = lambda since: False
    step = pages.view_for(app, app.entries[0])
    assert {k for k in "enter r n c x a d h z s m i".split() if step.by_accident(k)} == {"enter", "r", "n"}
    step.copy()
    assert {k for k in "enter r n c x a d h z s m i".split() if step.by_accident(k)} == {"r", "n", "d", "h"}
    report = pages.Report(app, step.entry, "It failed", "no paper", "the step", again="run again", go_on="next step all the same")
    assert {k for k in "enter r n x a d h".split() if report.by_accident(k)} == {"enter", "r", "n"}
