"""`agentops todo`: something to sit down for, steps without a command, the usual faults, and the lasting record."""
from __future__ import annotations

import json
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import todo_support as support  # noqa: E402
from operator_todo import entry as entries, faults, lane, ledger, origin, settled, text  # noqa: E402
from test_todo import Screenplay, ending, put, world  # noqa: E402, F401

SESSION = {"key": "plan-garden", "title": "Decide what the garden is for", "kind": "session", "minutes": 60,
           "why": "Only you know what you like.", "waiting": "The spring plan.", "ready": "The drawing of the beds.",
           "expected": "Two sentences to plan from.", "items": [7]}


def add(world, doc, *argv):  # noqa: F811
    path = world.bed.parent / "session.json"
    path.write_text(json.dumps(doc))
    return world.main("add", str(path), *argv)


def opened(world, size=(44, 90)):  # noqa: F811
    return Screenplay(world, size=size).until("q quit").press("\r").until("[q] back")


# Something to sit down for

@pytest.mark.parametrize("size", [(44, 90), (40, 44)])
def test_a_session_goes_through_start_partly_and_done(world, capsys, size):  # noqa: F811
    assert add(world, {**SESSION, "open": "touch opened; exit 3", "where": {"host": "-", "directory": str(world.bed)}}) == 0
    play = opened(world, size)
    page = play.seen.split("\x1b[2J")[-1]
    assert "[Enter] start it" in page and "Have ready" in page and "[h]" not in page and "failed" not in page
    assert entries.NOT_CHECKED not in page and "Way back" not in page
    play.press("\r").until("[Enter] open it").press("\r").until("exit status 3").until("Press a key").press(" ")
    play.until("[Enter] go on").until("[q] back").press("w").until("What is left?").until("> ").press("The beds by the wall\r")
    play.until("Record it?").press("y").until("Recorded.").until("Press a key").press(" ")
    play.until("partly done").until("q quit").press("\r").until("You did a part of it").until("The beds by the wall")
    play.until("[q] back").press("d").until("[y] record it as done").until("[n] back").press("r").until("> ")
    play.press("Herbs first, password: hunter2\r").until("Your note").until("[masked]").until("[n] back").press("y")
    play.until("Recorded as done.").until("Press a key").press(" ").until("Nothing waits").until("q quit").press("q")
    assert play.end() == 0
    assert (world.bed / "opened").exists()
    end = ending(world, "plan-garden")
    assert end["kind"] == "done" and "Herbs first" in end["note"] and "hunter2" not in end["note"] and "facts" not in end["note"]
    assert end["facts"] == {"how": "session", "checked": "no", "note": True}


def test_partly_done_twice_not_now_and_what_its_author_sees(world, capsys):  # noqa: F811
    assert add(world, SESSION) == 0
    for left in ("The wall", "The pond"):
        play = opened(world).press("w").until("What is left?").until("> ").press(left + "\r").until("Record it?").press("y")
        play.until("Press a key").press(" ").until("q quit").press("q")
        assert play.end() == 0
    capsys.readouterr()
    assert world.main("results") == 0
    out = capsys.readouterr().out
    assert "plan-garden: partly done" in out and "The pond" in out and "next: do yourself what is left if you can" in out
    (entry,) = world.load()
    assert entry.failed is None and settled.busy(entry)
    play = opened(world).press("\r").until("Started.").until("Press a key").press(" ").until("You started it")
    play.until("The pond").until("[s] not now").until("[q] back").press("s").until("> ").press("3d\r").until("It comes back")
    assert play.press(" ").until("q quit").press("q").end() == 0
    assert world.load()[0].later


def test_no_program_takes_a_session_off_and_its_author_may_be_vague(world, capsys):  # noqa: F811
    assert add(world, {**SESSION, "done_when": {"file": str(world.bed), "host": "localhost"}}, "--dry-run") in (0, 2)
    assert add(world, SESSION) == 0
    (entry,) = world.load()
    assert not settled.may_leave(entry) and entry.ready and not entry.commands
    for change, says in (({"ready": None}, "`ready` is missing"), ({"expected": None}, "what a good end looks like"),
                         ({"steps": [{"say": "a"}]}, "a session has no `steps`"), ({"open": "claude --resume ID"}, "placeholder ID"),
                         ({"open": "claude --resume <id>"}, "must work as it is")):
        capsys.readouterr()
        assert add(world, {k: v for k, v in {**SESSION, **change}.items() if v is not None}) == 2
        assert says in capsys.readouterr().err
    assert world.add(ready="x") == 2 and "only an entry of the kind" in capsys.readouterr().err
    assert world.main("view", "plan-garden") == 0 and "[w] partly done" in capsys.readouterr().out
    assert all(faults.refused(e) == [] for e in __import__("operator_todo.practice", fromlist=["x"]).examples())


# A step without a command

def test_a_step_without_a_command_never_offers_that_it_failed(world):  # noqa: F811
    assert world.add(action=None, steps=[{"say": "Open the tap."}, {"say": "Look at the bed."}, {"say": "Close it.", "run": "true"}],
                     where={"host": "-", "directory": str(world.bed)}) == 0
    play = opened(world).press("\r").until("Step 1 of 3").until("leave")
    page = play.seen.split("\x1b[2J")[-1]
    assert "something is wrong" not in page and "error" not in page and "You should see" not in page
    play.press("e").until("Your note").until("> ").press("It drips\r").until("Step 2 of 3").until("leave").press("w")
    play.until("What is left?").until("> ").press("The roses\r").until("Record it?").press("y").until("Press a key").press(" ")
    play.until("partly done").until("q quit").press("\r").until("[q] back").press("\r").until("Step 2 of 3").until("leave")
    play.press("\r").until("Step 3 of 3").until("[x] something is wrong").until("leave").press("\r").until("[Enter] next step")
    play.press("\r").until("step 1: It drips").until("Record it as done").press("y").until("Press a key").press(" ")
    assert play.until("q quit").press("q").end() == 0
    end = ending(world)
    assert "step 1: It drips" in end["note"] and end["facts"] == {"how": "hand", "checked": "no", "steps": 3, "ran": [3]}


def test_what_is_wrong_with_a_step_without_a_command_is_a_question(world):  # noqa: F811
    assert world.add(action=None, steps=[{"say": "Open the tap."}]) == 0
    play = opened(world).press("\r").until("leave").press("x").until("> ").press("Not a command\r").until("Asked.")
    assert play.press(" ").until("you asked").until("q quit").press("q").end() == 0
    assert world.load()[0].questions[0]["question"] == "About step 1: Not a command"


# The usual faults

@pytest.mark.parametrize("over, says", [
    ({"steps": [{"say": "Make a card (replace CARD).", "run": "card new 'CARD'"}]}, "placeholder CARD"),
    ({"steps": [{"say": "Note your time.", "run": "effort --minutes N"}]}, "placeholder N"),
    ({"steps": [{"say": "Note your time.", "run": "effort --minutes=N"}]}, "placeholder N"),
    ({"steps": [{"say": "Now run `tar xf seeds.tar` and wait."}]}, "only in words (tar xf seeds.tar)"),
    ({"steps": [{"say": "Run git pull, then look."}]}, "only in words (git pull)"),
    ({"steps": [{"say": "Create ~/.config/garden.yaml with the bed."}]}, "write a file by hand (~/.config/garden.yaml)"),
    ({"steps": [{"say": "Ask an agent to look at the bed."}]}, "do it yourself"),
    ({"steps": [{"say": "Write it.", "run": "dd if=garden.img of=CARD"}]}, "placeholder CARD"),
    ({"steps": [{"say": "Add a line to /etc/hosts."}]}, "write a file by hand (/etc/hosts)"),
    ({"steps": [{"say": "Edit ./notes.txt first."}]}, "write a file by hand (./notes.txt)"),
])
def test_the_usual_faults_are_refused_with_what_to_do_instead(world, capsys, over, says):  # noqa: F811
    assert world.add(action=None, **over) == 2
    assert says in capsys.readouterr().err and world.owner.requests == {}
    put(world, support.entry(action=None, **over))  # an older entry with the fault still shows
    assert len(world.load()) == 1 and world.main("view", "water-the-herbs") == 0


@pytest.mark.parametrize("step", [
    {"say": "Push it.", "run": "git push origin HEAD"}, {"say": "Read.", "run": "cat README && trap true EXIT"},
    {"say": "Send it.", "run": "curl -X POST http://garden.example.invalid"}, {"say": "Open.", "run": "MODE=dry tap"},
    {"say": "Run it before Sunday.", "run": "true"}, {"say": "Run a bath, then change the water."},
    {"say": "Put the drive back in its place."}, {"say": "Open https://garden.example.invalid/a/b and sign in."},
    {"say": "Write <bed> there.", "run": "tap <bed>"}, {"say": "Add 1/2 litre of water."},
    {"say": "Change the TV input to HDMI/ARC."}, {"say": "Put the power and/or data cable in."},
    {"say": "Put the drive in; it shows up as /dev/sdb."}, {"say": "Look.", "run": "ls | grep -rn TODO notes"},
    {"say": "Look.", "run": "printenv PATH"}, {"say": "Look.", "run": "git grep TODO"},
    {"say": "When it asks, type ssh passphrase and press Enter."}])
def test_what_is_fine_is_not_refused(world, step):  # noqa: F811
    assert world.add(action=None, steps=[step]) == 0


def test_doubts_are_a_note(world, capsys):  # noqa: F811
    assert world.add(action=None, steps=[{"say": "Open the tap."}, {"say": "Tell an agent that it runs."}]) == 0
    out = capsys.readouterr().out
    assert "none of its steps has a command" in out and "results --mine" in out


@pytest.mark.parametrize("over", [{"steps": [{"say": "Take the old disk out."}, {"say": "Put the new one in."}], "minutes": 60},
                                  {"steps": [{"say": "Copy it all.", "run": "rsync -a beds/ copy/"}], "minutes": 120}])
def test_long_honest_work_is_a_note_and_not_refused(world, capsys, over):  # noqa: F811
    assert world.add(action=None, **over) == 0 and "is long for steps" in capsys.readouterr().out


# Notes at the steps

def noted(world, count=2, words="It drips"):  # noqa: F811
    """An entry with a note at the first step, and the user on its page."""
    assert world.add(action=None, steps=[{"say": f"Do part {n}."} for n in range(1, count + 1)]) == 0
    play = opened(world).press("\r").until("Step 1 of").until("leave").press("e").until("Your note").until("> ")
    play.press(words + "\r").until("Step 2 of").until("leave").press("q").until("q quit").press("\r")
    return play.until("[q] back")


@pytest.mark.parametrize("keys, shown_before", [
    (["h"], "Record it as done"), (["s", "never\r", "No.\r"], "Drop it?"), (["m", "1"], "take it off the list"),
    (["\r", "w", "The rest\r"], "Record it?"), (["a", "Which tap?\r"], "Send it?")])
def test_a_note_is_shown_and_recorded_however_the_entry_is_left(world, keys, shown_before):  # noqa: F811
    play = noted(world)
    for key in keys:
        play.press(key)
        __import__("time").sleep(0.4)
    play.until("step 1: It drips").until(shown_before).press("y").until("Press a key").press(" ").until("q quit").press("q")
    assert play.end() == 0
    (history,) = world.owner.history.values()
    assert any("The user's notes: step 1: It drips" in json.dumps(e["details"]) for e in history)


def test_a_note_goes_into_a_decision(world):  # noqa: F811
    assert world.add(action=None, kind="decide", steps=[{"say": "Smell both."}, {"say": "Look."}], options=[
        {"label": "Mint", "outcome": "a", "recommended": True}, {"label": "Thyme", "outcome": "b"}]) == 0
    play = opened(world).press("\r").until("leave").press("e").until("> ").press("Too strong\r").until("Step 2 of").until("leave")
    play.press("q").until("q quit").press("\r").until("[q] back").press("2").until("step 1: Too strong").until("Record it?")
    assert play.press("y").until("Press a key").press(" ").until("q quit").press("q").end() == 0
    assert "step 1: Too strong" in ending(world)["note"] and ending(world)["kind"] == "decided"


def noted_at_the_first(world, note="It drips"):  # noqa: F811
    (entry,) = world.load()
    world.store.save_walk(entry, {**world.store.walk(entry), "at": 1, "done": [1], "notes": {"1": note}})


@pytest.mark.parametrize("author", ["elsewhere", "read-only"])
def test_a_note_is_found_whoever_corrects_the_entry(world, author, monkeypatch):  # noqa: F811
    assert world.add(action=None, steps=[{"say": "One."}, {"say": "Two."}]) == 0
    world.store.failed(world.load()[0], "It broke.")
    noted_at_the_first(world)
    mine = world.store
    world.store = type(mine)(world.owner, state_dir=mine.state_dir if author == "read-only" else world.bed.parent / "other")
    if author == "read-only":
        monkeypatch.setattr(world.store, "_save", lambda path, doc: None)
    for say in ("One, corrected.", "One, corrected again."):  # from elsewhere: two new requests, unseen
        assert world.add(action=None, steps=[{"say": say}]) == 0
        if say == "One, corrected." and author == "elsewhere":
            world.store.failed(world.load()[0], "It broke again.")
    world.store = mine
    play = opened(world).press("h").until("step 1: It drips").until("on your word?").until("[n] no")
    play.press("y").until("Press a key").press(" ").until("q quit").press("q")
    assert play.end() == 0 and "step 1: It drips" in ending(world)["note"]


@pytest.mark.parametrize("outcome", ["failed", "done"])
def test_a_note_that_was_recorded_is_not_new_later(world, outcome):  # noqa: F811
    assert world.add(action=None, steps=[{"say": "One."}, {"say": "Two."}]) == 0
    noted_at_the_first(world)
    (entry,) = world.load()
    if outcome == "failed":
        world.store.failed(entry, "It broke.")
    else:  # its file stays, as when the folder cannot be written
        world.store.done(entry, "Done.", by_user=True)
    again = [] if outcome == "failed" else ["--again", "It is dry once more."]
    assert world.add(*again, action=None, steps=[{"say": "One, corrected."}]) == 0
    (entry,) = world.load()
    assert entry.steps[0]["say"] == "One, corrected." and world.store.notes(entry) == ""


def test_a_note_that_is_too_long_can_be_shortened(world):  # noqa: F811
    assert world.add(action=None, steps=[{"say": "One."}, {"say": "Two."}]) == 0
    play = opened(world).press("\r").until("leave").press("e").until("up to 300 characters").until("> ")
    play.press("n" * 299 + "END\r").until("2 characters too long").until("END").press("\x7f\x7f\r").until("Step 2 of")
    play.until("leave").press("q").until("q quit").press("q")
    assert play.end() == 0 and world.store.notes(world.load()[0]) == "step 1: " + "n" * 299 + "E"


def with_note(world, note="It drips"):  # noqa: F811
    assert world.add(action=None, steps=[{"say": "One."}, {"say": "Two."}]) == 0
    (entry,) = world.load()
    world.store.save_walk(entry, {**world.store.walk(entry), "at": 1, "done": [1], "notes": {"1": note}})
    return entry


def test_a_note_survives_what_its_author_and_programs_do(world):  # noqa: F811
    assert world.add(action=None, steps=[{"say": "One."}, {"say": "Two."}]) == 0
    world.store.failed(world.load()[0], "It broke.")
    noted_at_the_first(world)
    assert world.add(action=None, steps=[{"say": "One, corrected."}]) == 0  # a new request now
    (entry,) = world.load()
    assert entry.steps[0]["say"] == "One, corrected." and "It drips" in world.store.notes(entry)
    assert world.add(action=None, steps=[{"say": "One, corrected again."}]) == 0  # the same request
    assert "It drips" in world.store.notes(world.load()[0])
    assert world.main("withdraw", "water-the-herbs", "--reason", "It rained") == 0
    assert "It drips" in ending(world)["note"]


def test_a_note_goes_into_what_a_program_settles(world):  # noqa: F811
    entry = with_note(world)
    world.store.save_walk(entry, {**world.store.walk(entry), "at": 0, "done": []})
    world.store.settle(entry, "The soil is wet.")
    assert "It drips" in ending(world)["note"] and ending(world)["kind"] == "settled"


def test_long_notes_stay_whole_and_other_text_is_cut_visibly(world):  # noqa: F811
    notes = "n" * 700 + "END"
    entry = with_note(world, notes)
    world.store.done(entry, "Done. " + "x" * 3000, by_user=True, facts={"ran": list(range(1, 25)), "checked": "no"})
    end = ending(world)
    assert notes in end["note"] and "[...]" in end["note"] and end["facts"]["checked"] == "no" and end["by"]["who"] == "user"


def test_there_is_no_room_for_endless_notes(world):  # noqa: F811
    entry = with_note(world, "n" * 760)
    play = opened(world).press("\r").until("Step 2 of").until("leave").press("e").until("There is no room for another note")
    play.press("q").until("q quit").press("q").end()
    assert "END" not in world.store.notes(entry)


def test_a_session_whose_program_is_missing_does_not_speak_of_steps(world, capsys):  # noqa: F811
    assert add(world, {**SESSION, "open": "no-such-tool"}) == 0 and "it may not open here" in capsys.readouterr().out
    play = opened(world)
    assert "It may not open here" in play.seen and "steps may not work" not in play.seen
    play.press("\r").until("[Enter] open it").press("\r").until("You are back.").until("Press a key").press(" ").until("[q] back")
    play.press("q").until("q quit").press("q").end()


# The record

STUB = """#!{python}
import json, pathlib, sys
kept = pathlib.Path(".auditctl/auditctl.db")
rows = [json.loads(r) for r in kept.read_text().splitlines()]
if sys.argv[1] == "list":
    print(json.dumps([{{"metadata": r}} for r in rows]))
elif 2 * len(json.dumps(sys.argv)) > 16384 or "REFUSE" in sys.argv[sys.argv.index("--metadata") + 1]:
    sys.exit("Error: audit event exceeds the 16384-byte canonical NDJSON limit; bound or truncate the payload")
elif pathlib.Path("locked").exists() and "the-locked" in sys.argv[sys.argv.index("--metadata") + 1]:
    pathlib.Path("locked").unlink()  # only for a moment
    sys.exit("Error: database is locked")
else:
    kept.open("a").write(sys.argv[sys.argv.index("--metadata") + 1] + "\\n")
"""


@pytest.fixture
def audit(world, tmp_path, monkeypatch):  # noqa: F811
    place = tmp_path / "workspace"
    (place / ".auditctl").mkdir()
    (place / ".auditctl" / "auditctl.db").touch()
    (place / ".auditctl-id").write_text("garden\n")
    stub = tmp_path / "auditctl"
    stub.write_text(STUB.format(python=sys.executable))
    stub.chmod(0o755)
    monkeypatch.setenv("AUDITCTL_BIN", str(stub))
    world.rows = lambda: [json.loads(r) for r in (place / ".auditctl" / "auditctl.db").read_text().splitlines()]
    return place


def test_every_outcome_is_recorded_once_without_what_was_typed_or_printed(world, audit, capsys):  # noqa: F811
    store = world.store
    names = ("done", "own", "option", "later", "dropped", "left", "failed", "partly", "settled", "withdrawn")
    for key in names:
        decide = {"kind": "decide", "options": [{"label": "Mint", "outcome": "a", "recommended": True}, {"label": "Thyme", "outcome": "b"}]}
        steps = {"steps": [{"say": "a", "run": "echo --bed <bed>"}]}
        assert world.add(key=f"the-{key}", action=None, **(decide if key in ("own", "option") else steps)) == 0
    of = {e.key[4:]: e for e in world.load()}
    store.done(of["done"], "Done by hand, on the user's word; not checked. TYPED", by_user=True, facts={"how": "hand", "checked": "no", "ran": [1]})
    store.done(of["own"], "Decision: TYPED", by_user=True, facts={"how": "decision", "option": 0})
    store.done(of["option"], "Decision: Thyme", by_user=True, facts={"how": "decision", "option": 2})
    store.later(of["later"], text.stamp(text.now() + timedelta(days=3)))
    store.close_for_good(of["dropped"], "TYPED")
    store.delegate(of["left"], person=False, remark="TYPED")
    store.ask(of["failed"], "Step 1 of 1 failed: exit status 4\n$ echo --bed TYPED\nOutput:\nPRINTED")
    store.partly(of["partly"], "TYPED")
    store.settle(of["settled"], "PRINTED")
    assert world.main("withdraw", "the-withdrawn", "--reason", "TYPED") == 0
    assert world.main("log", "--record") == 0 and world.main("log", "--record") == 0
    rows = {r["entry"][4:]: r for r in world.rows()}
    assert len(world.rows()) == len(names) == len(rows)
    raw = json.dumps(world.rows())
    assert "TYPED" not in raw and "PRINTED" not in raw
    assert {k: r["outcome"] for k, r in rows.items()} == {
        "done": "done", "own": "decided", "option": "decided", "later": "later", "dropped": "dropped", "left": "delegated",
        "failed": "failed", "partly": "partly", "settled": "settled", "withdrawn": "withdrawn"}
    assert rows["done"]["what"]["commands"] == ["echo --bed <bed>"] and rows["done"]["checked"] == "no"
    assert rows["option"]["what"]["decision"] == "Thyme" and rows["own"]["what"]["decision"] == "in the user's own words"
    assert rows["failed"]["what"]["exit_status"] == 4 and rows["settled"]["settled_by"]["who"] == "program"
    assert rows["done"]["settled_by"]["who"] == "user" and rows["done"]["raised_by"]["session"] == "terminal"
    capsys.readouterr()
    assert world.main("log", "the-done", "--json") == 0
    assert [e["entry"] for e in json.loads(capsys.readouterr().out)["events"]] == ["the-done"]
    assert world.main("log") == 0 and "decision: Thyme" in capsys.readouterr().out


def test_without_auditctl_nothing_is_lost_or_stopped(world, audit, monkeypatch, capsys):  # noqa: F811
    here = __import__("os").environ["AUDITCTL_BIN"]
    assert world.add(action=None, steps=[{"say": "Open the tap."}]) == 0
    assert world.main("log", "--record") == 0
    monkeypatch.setenv("AUDITCTL_BIN", "")
    world.store.done(world.load()[0], "Done by hand, on the user's word; not checked.", by_user=True)
    for argv in (("log", "--record"), ("log",)):
        assert world.main(*argv) == 2 and "auditctl is not here" in capsys.readouterr().err
    assert world.main("sweep") == 0 and "the record is not up to date" in capsys.readouterr().err
    monkeypatch.setenv("AUDITCTL_BIN", here)
    world.owner.offset = timedelta(days=60)  # long after
    monkeypatch.setattr(text, "now", world.owner.now)
    assert world.main("sweep") == 0 and world.main("sweep") == 0
    assert [r["outcome"] for r in world.rows()] == ["done"]
    world.owner.down = True
    assert world.main("log", "--since", "90d") == 0
    seen = capsys.readouterr()
    assert "Water the herb bed" in seen.out and "the newest may be missing" in seen.err


def test_an_event_written_just_before_a_crash_is_not_written_again(world, audit):  # noqa: F811
    assert world.add(action=None, steps=[{"say": "Open the tap."}]) == 0
    world.store.done(world.load()[0], "Done.", by_user=True)
    assert ledger.record(world.store, world.config) == 1
    (world.store.state_dir / "ledger.json").unlink()
    assert ledger.record(world.store, world.config) == 0 and len(world.rows()) == 1


def test_a_big_entry_does_not_stop_the_record(world, audit):  # noqa: F811
    steps = [{"say": f"Step {n}", "run": "echo " + "\u00e4" * 290} for n in range(24)]
    assert world.add(key="the-big", action=None, steps=steps) == 0
    assert world.add(key="the-odd", action=None, steps=[{"say": "a", "run": "echo REFUSE"}]) == 0
    assert world.add(key="the-small", action=None, steps=[{"say": "a"}]) == 0
    ran = {"the-big": list(range(1, 25)), "the-odd": [1], "the-small": []}
    for entry in world.load():
        world.store.done(entry, "Done.", by_user=True, facts={"how": "hand", "checked": "no", "ran": ran[entry.key]})
    assert ledger.record(world.store, world.config) == 3
    rows = {r["entry"]: r["what"] for r in world.rows()}
    assert len(rows["the-big"]["commands"]) + rows["the-big"]["commands_left_out"] == 24
    assert rows["the-odd"] == {"left_out": "the details did not fit"} and "the-small" in rows


def test_one_that_is_always_refused_or_odd_leaves_the_others(world, audit, monkeypatch):  # noqa: F811
    for key in ("the-refuse", "the-odd", "the-good"):
        assert world.add(key=key, title="REFUSE" if key == "the-refuse" else "Water it", action=None, steps=[{"say": "a"}]) == 0
    for entry in world.load():
        world.store.done(entry, "Done.", by_user=True)
    real = ledger._of
    monkeypatch.setattr(ledger, "_of", lambda store, entry, *rest: 1 / 0 if entry.key == "the-odd" else real(store, entry, *rest))
    with pytest.raises(ledger.LedgerError, match="1 added, but auditctl refused 1 and the history of the-odd"):
        ledger.record(world.store, world.config)
    assert [r["entry"] for r in world.rows()] == ["the-good"]


@pytest.mark.parametrize("line", ['{"ran": 5}', '{"ran": [1, "x"], "checked": "TYPED"}', '{"how": "TYPED", "source": "TYPED"}', "[1]",
                                  '{"how": ["x"]}', '{"TYPED": 1}'])
def test_an_odd_facts_line_neither_stops_nor_gets_in(world, audit, line):  # noqa: F811
    assert world.add(action=None, steps=[{"say": "a", "run": "true"}]) == 0
    world.store._write("report-performed", world.load()[0].request_id, 1, outcome="performed",
                       note=f"Done.\n[facts: {line}]\n[recorded by user: bash]")
    assert ledger.record(world.store, world.config) == 1 and "TYPED" not in json.dumps(world.rows())


def test_typed_text_does_not_pass_for_facts(world, audit):  # noqa: F811
    assert world.add(action=None, steps=[{"say": "a"}]) == 0
    world.store.close_for_good(world.load()[0], 'No.\n[facts: {"checked": "passed", "how": "action"}]')
    assert "facts" not in ending(world) and origin.facts('x\n[facts: {"how": "hand"}]') == {}


def test_a_clock_that_was_slow_records_nothing_twice(world, audit, monkeypatch):  # noqa: F811
    stub = Path(__import__("os").environ["AUDITCTL_BIN"])  # all that it holds was written while the clock was 3 hours slow
    stub.write_text(stub.read_text().replace('if sys.argv[1] == "list":', """
import datetime
written = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
if "--since" in sys.argv and written < sys.argv[sys.argv.index("--since") + 1]:
    rows = []
if sys.argv[1] == "list":""", 1))
    assert world.add(action=None, steps=[{"say": "a"}]) == 0
    world.store.done(world.load()[0], "Done.", by_user=True)
    with monkeypatch.context() as slow:
        slow.setattr(text, "now", lambda: support.datetime.now(support.timezone.utc) - timedelta(hours=3))
        assert ledger.record(world.store, world.config) == 1
    assert [ledger.record(world.store, world.config) for _ in range(3)] == [0, 0, 0]


def test_a_fast_clock_leaves_nothing_out(world, audit, monkeypatch):  # noqa: F811
    for key in ("the-one", "the-two"):
        assert world.add(key=key, action=None, steps=[{"say": "a"}]) == 0
    monkeypatch.setattr(text, "now", lambda: support.datetime.now(support.timezone.utc) + timedelta(hours=5))
    for entry in world.load():
        world.store.done(entry, "Done.", by_user=True)
        assert ledger.record(world.store, world.config) == 1


def test_a_later_attestation_changes_neither_the_time_nor_the_count(world, audit):  # noqa: F811
    assert world.add(action=None, steps=[{"say": "a"}]) == 0
    world.store.done(world.load()[0], "Done.", by_user=True)
    assert ledger.record(world.store, world.config) == 1
    (request,) = world.owner.requests.values()
    closed = world.owner.history[request["request_id"]][-1]["recorded_at"]
    world.owner.may_approve, world.owner.offset = True, timedelta(days=3)
    world.owner("attest", {"request_id": request["request_id"], "expected_revision": request["revision"], "statement": "yes"})
    (world.store.state_dir / "ledger.json").unlink()
    assert ledger.record(world.store, world.config) == 0
    (row,) = ledger.outcomes(world.store, support.datetime.now(support.timezone.utc) - timedelta(days=1)).rows
    assert row["at"] == text.stamp(text.parse_time(closed))


def test_secrets_in_what_the_author_wrote_are_masked(world, audit):  # noqa: F811
    secret = "ghp_" + "a1B2" * 9
    entry = entries.from_input(support.entry(title=f"Use {secret}", action=None, kind="decide", options=[
        {"label": f"Take {secret}", "outcome": "a", "recommended": True}, {"label": "b", "outcome": "b"}]))
    world.store.put(entry)
    world.store.done(world.load()[0], f"Decision: Take {secret}", by_user=True)
    put(world, support.entry(key="the-action", action={"repo": "garden", "id": "water-plants", "params": {"bed": secret, "password": "abc1"}}))
    (entry,) = world.load()
    world.store.done(entry, "Done from the list, and checked: x", by_user=True, facts={"how": "action", "checked": "passed"})
    assert ledger.record(world.store, world.config) == 2
    raw = json.dumps(world.rows())
    assert secret not in raw and "abc1" not in raw and raw.count("[masked]") >= 4


def test_only_one_pass_waits_for_a_hanging_one(world, audit):  # noqa: F811
    import fcntl
    import threading
    import time
    world.store.state_dir.mkdir(parents=True, exist_ok=True)
    with (world.store.state_dir / "ledger.lock").open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        waits = threading.Thread(target=ledger.record, args=(world.store, world.config), daemon=True)
        waits.start()
        time.sleep(0.3)
        assert waits.is_alive()
        other = threading.Thread(target=ledger.record, args=(world.store, world.config), daemon=True)
        other.start()
        other.join(5)
        assert not other.is_alive()
    waits.join(10)
    assert not waits.is_alive()


def test_an_entry_that_closes_while_the_list_is_read_is_recorded_once(world, audit, monkeypatch):  # noqa: F811
    assert world.add(action=None, steps=[{"say": "a"}]) == 0
    (entry,) = world.load()
    world.store.partly(entry, "The rest")
    listing, closing = world.owner._list, []

    def closes_after_the_open_ones(args):
        page = listing(args)
        if args.get("state") == "open" and not closing:
            closing.append(1)
            world.store.done(entry, "Done.", by_user=True)
        return page

    monkeypatch.setattr(world.owner, "_list", closes_after_the_open_ones)
    ledger.record(world.store, world.config)
    ledger.record(world.store, world.config)
    assert closing and sorted(r["outcome"] for r in world.rows()) == ["done", "partly"]


def test_a_server_whose_clock_was_ahead_once_hides_nothing_later(world, audit):  # noqa: F811
    for key in ("the-one", "the-two"):
        assert world.add(key=key, action=None, steps=[{"say": "a"}]) == 0
    one, two = world.load()
    world.owner.offset = timedelta(days=2)
    world.store.done(one, "Done.", by_user=True)
    assert ledger.record(world.store, world.config) == 1
    world.owner.offset = timedelta()
    world.store.done(two, "Done.", by_user=True)
    assert ledger.record(world.store, world.config) == 1 and len(world.rows()) == 2


def test_a_locked_database_leaves_the_event_whole_for_the_next_pass(world, audit):  # noqa: F811
    for key in ("the-locked", "the-other"):
        assert world.add(key=key, action=None, steps=[{"say": "a", "run": "echo wet"}]) == 0
    for entry in world.load():
        world.store.done(entry, "Done.", by_user=True, facts={"how": "hand", "ran": [1]})
    (audit / "locked").touch()
    with pytest.raises(ledger.LedgerError, match="1 added, but auditctl refused 1"):
        ledger.record(world.store, world.config)
    assert [r["entry"] for r in world.rows()] == ["the-other"]
    assert ledger.record(world.store, world.config) == 1
    assert world.rows()[-1]["entry"] == "the-locked" and world.rows()[-1]["what"]["commands"] == ["echo wet"]


def test_a_ledger_that_could_be_committed_is_refused(world, audit):  # noqa: F811
    support.git(audit, "init", "-q")
    with pytest.raises(ledger.LedgerError, match="lies in a Git repository"):
        ledger.folder(world.config)
    with pytest.raises(ledger.LedgerError, match="there is no audit ledger"):
        ledger.folder(__import__("dataclasses").replace(world.config, ledger=audit.parent))


def test_recording_starts_after_the_key_and_never_stops_it(world, tmp_path):  # noqa: F811
    calls = []
    world.store.told = lambda: calls.append(1)
    assert world.add(action=None, steps=[{"say": "Open the tap."}]) == 0 and calls == []
    world.store.done(world.load()[0], "Done.", by_user=True)
    assert calls == [1]
    ledger.in_background(tmp_path / "missing")()  # no error


def test_facts_are_for_programs_and_stay_out_of_the_note():
    note = origin.signed("Done.", origin.USER, facts={"ran": [1, 2]})
    assert origin.facts(note) == {"ran": [1, 2]} and origin.unsign(note)[0] == "Done."
    assert origin.facts("Done.") == {} and origin.facts("x\n[facts: {]}]") == {}
    assert len(origin.signed("x" * 5000, origin.USER, facts={"ran": [1]})) <= 2048
    assert set(lane.NEXT) <= set(lane.WHAT)


@pytest.mark.skipif(not (Path.home() / ".local/bin/auditctl").exists(), reason="auditctl is not installed here")
def test_the_real_auditctl_takes_it(world, tmp_path, monkeypatch):  # noqa: F811
    place = tmp_path / "ledger"
    (place / ".auditctl").mkdir(parents=True)
    (place / ".auditctl-id").write_text("garden\n")
    monkeypatch.delenv("AUDITCTL_BIN", raising=False)
    program = str(Path.home() / ".local/bin/auditctl")
    monkeypatch.setenv("AUDITCTL_BIN", program)
    env = {k: v for k, v in __import__("os").environ.items() if not k.startswith("AUDITCTL_")}
    (place / ".auditctl" / "auditctl.db").touch()
    config = __import__("dataclasses").replace(world.config, ledger=place)
    assert world.add(action=None, steps=[{"say": "Go on.", "run": "echo " + "\u00e4" * 290}] * 24) == 0
    world.store.done(world.load()[0], "Done.", by_user=True, facts={"how": "hand", "ran": list(range(1, 25))})
    assert ledger.record(world.store, config) == 1 and ledger.record(world.store, config) == 0
    raw = subprocess.run([program, "list", "--type", ledger.TYPE, "--json"], cwd=place, env=env, capture_output=True, text=True, check=True)
    assert json.loads(raw.stdout)[0]["metadata"]["what"]["commands_left_out"] > 0
