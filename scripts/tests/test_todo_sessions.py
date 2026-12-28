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
    play.press("\r").until("The user's notes: step 1: It drips").until("Record it as done").press("y").until("Press a key").press(" ")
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
    ({"steps": [{"say": "Do it all.", "run": "true"}], "minutes": 60}, "60 minutes is a project"),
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
    {"say": "Write <bed> there.", "run": "tap <bed>"}])
def test_what_is_fine_is_not_refused(world, step):  # noqa: F811
    assert world.add(action=None, steps=[step]) == 0


def test_doubts_are_a_note(world, capsys):  # noqa: F811
    assert world.add(action=None, steps=[{"say": "Open the tap."}, {"say": "Tell an agent that it runs."}]) == 0
    out = capsys.readouterr().out
    assert "none of its steps has a command" in out and "results --mine" in out


# The record

STUB = """#!{python}
import json, pathlib, sys
kept = pathlib.Path(".auditctl/auditctl.db")
rows = [json.loads(r) for r in kept.read_text().splitlines()]
if sys.argv[1] == "list":
    print(json.dumps([{{"metadata": r}} for r in rows]))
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
    assert world.add(action=None, steps=[{"say": "Open the tap."}]) == 0
    world.store.done(world.load()[0], "Done.", by_user=True)
    assert ledger.record(world.store, config) == 1 and ledger.record(world.store, config) == 0
    raw = subprocess.run([program, "list", "--type", ledger.TYPE, "--json"], cwd=place, env=env, capture_output=True, text=True, check=True)
    assert json.loads(raw.stdout)[0]["metadata"]["entry"] == "water-the-herbs"
