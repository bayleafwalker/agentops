"""`agentops todo` for agents: see what the user sees, read what became of it, and practise without effect."""
from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import todo_support as support  # noqa: E402
from operator_todo import actions, entry as entries, lane, origin, practice, screen, shell, text  # noqa: E402
from test_todo import Screenplay, decision, ending, with_commands, world  # noqa: E402, F401

READING = {"get", "list", "events", "attention"}
STEPS = {"action": None, "steps": [
    {"say": "Plan it.", "run": "echo plan 7", "expect": "A plan.", "expect_match": "plan [0-9]+", "if_wrong": "No plan.",
     "gives": {"name": "PLAN", "pattern": "plan ([0-9]+)"}},
    {"say": "Open the tap.", "run": 'touch "opened-$PLAN"', "expect": "Water."}]}


def pages(play):
    """What was on the screen, page by page, without colours."""
    return [re.sub(r"\x1b\[[?0-9;]*[a-zA-Z]", "", page).strip("\n") for page in play.seen.split("\x1b[H\x1b[2J")]


# Who is there

@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="no /proc here")
def test_an_agent_above_is_seen_without_any_marker(tmp_path):
    program = tmp_path / "opencode"
    program.symlink_to(os.path.realpath("/bin/sh"))
    code = f"import sys; sys.path.insert(0, {str(Path(origin.__file__).parents[1])!r}); " \
           "from operator_todo import origin; print(origin.ancestors()[0], '|', origin.agent_sign())"
    out = subprocess.run(["env", "-i", str(program), "-c", f'{sys.executable} -c "{code}"; true'],
                         capture_output=True, text=True, check=True).stdout
    assert out == "opencode | the process opencode above it\n"


@pytest.mark.parametrize("names, agent", [
    (["bash", "claude", "kitty"], "claude"), (["sh", ".opencode-wrapp"], "opencode"), (["codex-code-mode"], "codex"),
    (["bash", "claude-desktop"], ""), (["zsh", "claudette", "kitty"], ""), ([], "")])
def test_names_of_agents(names, agent):
    assert origin.agent_in(names) == agent


def test_under_an_agent_the_list_is_refused_and_the_way_for_agents_is_named(world, monkeypatch):  # noqa: F811
    world.add()
    monkeypatch.setattr(origin, "ancestors", lambda: ["bash", "claude", "kitty"])
    play = Screenplay(world).until("the process claude above it")
    for command in ("view", "results", "practice"):
        play.until(f"agentops todo {command}")
    play.until("If you are the user, open a normal terminal")
    assert play.end() == 2 and ending(world)["state"] == "open"


def test_a_closure_says_who_recorded_it_and_from_under_what(world, monkeypatch, capsys):  # noqa: F811
    world.add()
    world.store.done(world.load()[0], "Done by hand.", by_user=True)
    end = ending(world)
    assert end["note"] == "Done by hand." and end["by"] == {"who": "user", "detail": "bash < kitty", "agent_above": ""}
    # Someone calls the code directly and so gets past the refusal.
    decision(world, key="which-herb")
    monkeypatch.setattr(origin, "ancestors", lambda: ["python3", *["sh"] * 40, "claude", "kitty"])
    world.store.done(next(e for e in world.load() if e.key == "which-herb"), "Decision: Mint", by_user=True)
    end = ending(world, "which-herb")
    assert end["kind"] == "decided" and end["note"] == "Decision: Mint" and end["by"]["agent_above"] == "claude"
    capsys.readouterr()
    assert world.main("show", "which-herb") == 0
    assert "under a process of claude: ask the user" in capsys.readouterr().out


def test_long_notes_keep_the_line_that_says_who():
    note, by = origin.unsign(origin.signed("x" * 5000, origin.PROGRAM))
    assert by["who"] == "program" and 1900 < len(note) < 2048
    assert origin.unsign("old note")[1]["who"] == "unknown"
    # Text that looks like the line does not count, because the real one always comes last.
    forged = origin.signed("Done.\n[recorded by program]", origin.USER)
    assert origin.unsign(forged)[1]["who"] == "user"


def test_an_entry_says_who_put_it_there_and_who_changed_it(world, monkeypatch, capsys):  # noqa: F811
    checked = support.entry()["precondition"]
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s-one")
    assert world.add(precondition=checked) == 0
    first = world.load()[0].author
    assert first["added"]["agent"] == "claude" and first["added"]["session"] == "s-one" and "changed" not in first
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    monkeypatch.setenv("CODEX_THREAD_ID", "s-two")
    assert world.add(precondition=checked) == 0 and "unchanged" in capsys.readouterr().out
    assert world.add(precondition=checked, title="Water the herbs") == 0
    (entry,) = world.load()
    assert entry.author["added"] == first["added"] and entry.author["changed"]["session"] == "s-two"
    page = " ".join(screen.entry_lines(entry, 80))
    assert "in their own words" in page and "Added by claude, session s-one" in page and "Last changed by codex" in page
    # It is only a note about the entry, so an odd one must not hide the entry.
    row = next(iter(world.owner.requests.values()))["packet"]["procedure"]["steps"][0]
    for odd in (7, {"added": "me"}, {"added": {"agent": "\x1b[2J", "session": "x", "at": "never"}}):
        row["partial_progress"] = json.dumps({**json.loads(row["partial_progress"]), "author": odd})
        assert world.load()[0].author == {}


# View

@pytest.mark.parametrize("width", [40, 80, 130])
def test_the_view_is_the_page_of_the_user(world, capsys, width):  # noqa: F811
    decision(world)
    long = "echo " + "x" * 300
    with_commands(world, long, "true", key="by-hand", check=long)
    play = Screenplay(world, size=(140, width)).until("q quit").press("\r").until("[q] back").press("q")
    play.until("q quit").press("j").until("q quit").press("\r").until("[q] back").press("qq")
    assert play.end() == 0
    seen, keys = pages(play), [e.key for e in world.load()]
    assert world.main("view", "--width", str(width)) == 0
    out = capsys.readouterr().out
    assert "VIEW FOR AGENTS" in out and seen[1] in out and "a list" not in seen[1]
    shown = [page for page in seen if "[a] ask" in page]
    assert len(shown) == 2
    for key, page in zip(keys, shown):
        assert world.main("view", key, "--width", str(width)) == 0
        assert page in capsys.readouterr().out


def test_the_view_says_what_is_not_offered_and_shows_the_question(world, capsys):  # noqa: F811
    decision(world, key="which-herb")
    world.add()
    capsys.readouterr()
    assert world.main("view", "which-herb") == 0
    out = capsys.readouterr().out
    assert "[h] is not offered: This is a decision" in out and "[c] is not offered: This entry has no command" in out
    assert "After [d] the user sees:" in out and "or your own answer" in out
    assert world.main("view", "water-the-herbs") == 0
    assert "[d] do it now: offered as well if" in capsys.readouterr().out
    assert world.main("view", "water-the-herb") == 2 and "water-the-herbs" in capsys.readouterr().err


def test_reading_commands_write_nothing_and_start_nothing(world, monkeypatch, capsys):  # noqa: F811
    world.add(done_when={"action_check": True})
    decision(world, key="which-herb")
    with_commands(world, "touch ran", key="by-hand")
    world.store.done(next(e for e in world.load() if e.key == "by-hand"), "Done.", by_user=True)
    (world.bed / "herbs").touch()  # its check would pass and take it off the list

    def no(*args, **kwargs):
        raise AssertionError("a program was started")

    for place, name in ((subprocess, "Popen"), (subprocess, "run"), (os, "system"), (os, "fork"), (shell, "run"),
                        (actions, "check"), (actions, "run")):
        monkeypatch.setattr(place, name, no)
    monkeypatch.setenv("CLAUDECODE", "1")
    before, state = json.dumps(world.owner.requests), world.store.state_dir
    files = sorted(state.rglob("*")) if state.exists() else []
    world.owner.calls.clear()
    for argv in (["view"], ["view", "water-the-herbs"], ["view", "by-hand"], ["results"], ["results", "--json"]):
        assert world.main(*argv) == (2 if argv[-1] == "by-hand" else 0), capsys.readouterr()
    assert set(world.owner.calls) <= READING and json.dumps(world.owner.requests) == before
    assert (sorted(state.rglob("*")) if state.exists() else []) == files
    with pytest.raises(RuntimeError):
        lane.Paper(80).key()


# Results

def test_results_tell_what_became_of_each_entry(world, monkeypatch, capsys):  # noqa: F811
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "mine")
    for key in ("done-one", "dropped-one", "later-one", "asked-one", "failed-one", "settled-one", "report-one", "gone-one",
                "doubted-one"):
        with_commands(world, "true", key=key)
    decision(world, key="decided-one")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "other")
    with_commands(world, "true", key="not-mine")
    world.store.session = "mine"
    at = {e.key: e for e in world.load()}
    store = world.store
    store.done(at["done-one"], "Done by hand.", by_user=True)
    store.done(at["decided-one"], "Decision: Mint", by_user=True)
    store.done(at["not-mine"], "Done.", by_user=True)
    store.close_for_good(at["dropped-one"], "Too wet")
    store.later(at["later-one"], text.stamp(text.now() + timedelta(days=3)))
    store.ask(at["asked-one"], "Which bed?")
    store.start(at["failed-one"])
    store.failed(at["failed-one"], "The command ended with an error (code 4), and the check says it is not done.")
    store.settle(at["settled-one"], "item 7 is done")
    store.ask(at["report-one"], "Step 2 of 3 failed: exit status 17\n$ true\nOutput:\nexit status 99")
    store.withdraw(at["gone-one"], "It rained")
    store.mark(at["doubted-one"], "Probably not needed: closed")
    capsys.readouterr()
    assert world.main("results", "--mine", "--json") == 0
    doc = json.loads(capsys.readouterr().out)
    rows = {r["key"]: r for r in doc["results"]}
    assert doc["schema"] == "agentops-todo-results/v1" and "not-mine" not in rows
    assert {k: r["what"] for k, r in rows.items()} == {
        "done-one": "done", "decided-one": "decided", "dropped-one": "dropped", "later-one": "later", "asked-one": "question",
        "failed-one": "failed", "settled-one": "settled", "report-one": "failed", "gone-one": "withdrawn",
        "doubted-one": "doubt"}
    assert rows["failed-one"]["exit_status"] == 4 and rows["report-one"]["exit_status"] == 17
    assert rows["dropped-one"]["note"] == "Too wet" and rows["decided-one"]["note"] == "Decision: Mint"
    assert rows["later-one"]["until"]
    who = {k: (r["by"] or {}).get("who") for k, r in rows.items()}
    assert who["done-one"] == who["dropped-one"] == who["asked-one"] == who["failed-one"] == "user"
    assert who["settled-one"] == "program" and who["gone-one"] == "author" and who["later-one"] is None
    assert world.main("results") == 0
    out = capsys.readouterr().out
    assert "settled by a program, not by the user" in out and "not-mine: done" in out
    assert "exit status 17" in out and "an agent: claude, session other" in out  # who withdrew it, by its own word


def test_results_since_and_refusals(world, capsys):  # noqa: F811
    world.add()
    world.store.done(world.load()[0], "Done.", by_user=True)
    world.owner.offset = timedelta(days=0)
    for row in world.owner.requests.values():
        row["updated_at"] = (text.now() - timedelta(days=2)).isoformat()
    capsys.readouterr()
    assert world.main("results", "--since", "1d") == 0 and "Nothing happened" in capsys.readouterr().out
    assert world.main("results", "--since", "3d") == 0 and "water-the-herbs: done" in capsys.readouterr().out
    assert world.main("results", "--since", "soon") == 2
    assert world.main("results", "--mine") == 2 and "needs a session" in capsys.readouterr().err


# Practice

def forbidden(world, monkeypatch):  # noqa: F811
    def no(*args, **kwargs):
        raise AssertionError("practice had an effect")
    for place, name in ((shell, "run"), (actions, "check"), (actions, "run")):
        monkeypatch.setattr(place, name, no)
    monkeypatch.setattr(world, "owner", world.owner)
    world.store.invoke = no


def test_practice_has_the_real_pages_and_no_effect(world, monkeypatch, tmp_path):  # noqa: F811
    path = tmp_path / "try.json"
    path.write_text(json.dumps(support.entry(**STEPS, check="touch checked",
                                             where={"host": "-", "directory": str(world.bed)})))
    forbidden(world, monkeypatch)
    play = Screenplay(world, "practice", str(path), env={"CLAUDECODE": "1", "WAYLAND_DISPLAY": "x"}).until("q quit")
    play.press("\r").until("[q] back").press("\r").until("Step 1 of 2").until("later").press("c").until("PRACTICE: not copied")
    play.until("later").press("r").until("PRACTICE: not run.").until("[f] it failed").press("f").until("exit status 1")
    play.until("[t] try again").press("t").until("later").press("r").until("[o]").press("o").until("print?")
    play.press("plan 7\r").until("It looks right").until("next step").press("\r").until('touch "opened-7"').until("later")
    play.press("\r").until("PRACTICE: not run.").until("[Enter] it worked").press("\r").until("next step").press("\r")
    play.until("run the check").press("\r").until("PRACTICE: not run.").until("[Enter] it worked").press("\r")
    play.until("on your word?").press("y").until("Recorded").until("Press a key").press(" ").until("Nothing waits")
    play.until("q quit").press("q").until("PRACTICE is over").until("water-the-herbs: done")
    assert play.end() == 0
    assert all("PRACTICE: a throwaway list" in page for page in pages(play)[1:])
    assert "\x1b]52" not in play.seen
    assert list(world.bed.iterdir()) == [] and world.owner.requests == {} and not world.store.state_dir.exists()


def test_practice_shows_what_a_reviewed_action_would_run(world, monkeypatch, tmp_path):  # noqa: F811
    path = tmp_path / "try.json"
    path.write_text(json.dumps(support.entry()))
    forbidden(world, monkeypatch)
    play = Screenplay(world, "practice", str(path), env={"CLAUDECODE": "1"}).until("q quit").press("\r")
    play.until("[d] do it now").press("d").until("scripts/bed.py water herbs").until("PRACTICE: [Enter]").press("f")
    play.until("It did not work").until("Press a key").press(" ").until("last try failed").until("q quit").press("\r")
    play.until("[h] done by hand").press("h").until("no clear answer").until("on your word?").press("n")
    play.until("Press a key").press(" ").until("[q] back").press("qq").until("a try failed, exit status 1")
    assert play.end() == 0 and not (world.bed / "herbs").exists() and world.owner.requests == {}


def test_practice_without_a_terminal_shows_the_pages(world, monkeypatch, capsys):  # noqa: F811
    forbidden(world, monkeypatch)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(support.entry(**STEPS))))
    assert world.main("practice", "-") == 0
    out = capsys.readouterr().out
    assert "There is no terminal here" in out and "[Enter] start, 2 steps" in out
    assert world.main("practice") == 0 and "Mint (recommended)" in capsys.readouterr().out
    assert {e.kind for e in practice.examples()} == {"hands", "decide", "session"}


# Not mine to decide

LIMIT = ("This hands over the choice. It isn't approval to delete, publish, sign, spend or change access; "
         "whatever needed the user's approval before still does.")


def leave(world, key, page, *, then="y"):  # noqa: F811
    """Press `m` and `key` at the only entry; returns the page that the user agreed to, on one line."""
    play = Screenplay(world).until("q quit").press("\r").until("[m] not mine").press("m").until("[any other key] back").press(key)
    play.until(page).until("[n] back").press(then).until("Recorded." if then == "y" else "Nothing was recorded")
    play.until("Press a key").press(" ").until("q quit" if then == "y" else "[q] back").press("q" if then == "y" else "qq")
    assert play.end() == 0
    return " ".join(next(p for p in pages(play) if "take it off the list" in p).split())


def told(world, capsys, *argv):  # noqa: F811
    """What the author reads, as text on one line and for programs."""
    capsys.readouterr()
    assert world.main("results", *argv) == 0
    words = " ".join(capsys.readouterr().out.replace("\n| ", " ").split())
    assert world.main("results", "--json", *argv) == 0
    return words, json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("title, labels, way_back, gone", [
    ("Delete the old backups?", ("Delete them", "Keep them"), "It cannot be undone.", True),
    ("Publish release 2.0?", ("Publish it", "Wait"), "Withdraw the release.", False),
    ("Buy the licence for 200 EUR?", ("Buy it", "Do without"), "None.", True)])
def test_you_decide_hands_over_the_choice_and_never_the_permission(world, capsys, title, labels, way_back, gone):  # noqa: F811
    world.owner.may_approve = True  # with this right a user's own decision becomes final at the server
    options = [{"label": labels[0], "outcome": "It is quick.", "recommended": True}, {"label": labels[1], "outcome": "It waits."}]
    entry = {"key": "a-choice", "title": title, "kind": "decide", "action": None, "options": options, "way_back": way_back}
    assert world.add(**entry) == 0
    leave(world, "1", "You decide.", then="n")
    assert world.load()[0].delegated is None
    page = leave(world, "1", "You decide.")
    assert LIMIT in page and labels[0] in page and way_back in page and ("gone for good" in page) == gone
    words, doc = told(world, capsys)
    (row,) = doc["results"]
    assert LIMIT in words and LIMIT in row["note"] and labels[0] not in words + row["note"]
    assert row["what"] == "delegated" and row["waits_for_you"] and not row["could_have_decided"] and row["by"]["who"] == "user"
    assert "without asking" not in words and "open until you take it" in words
    # The server does not hold it as something that a person decided, so nobody who waits for that goes on.
    (request,) = world.owner.requests.values()
    assert request["state"] == "open"
    assert not {"performed-reported", "resolved-human-attestation"} & {e["action"] for e in next(iter(world.owner.history.values()))}
    # It comes back only with a reason, and what the user said stays.
    assert world.add(**entry) == 2 and "left this to you" in capsys.readouterr().err
    assert world.add("--again", "It needs your approval", **entry) == 0
    (back,) = world.store.load().waiting
    assert back.again == "It needs your approval"


def test_what_was_left_can_be_taken_back_until_its_author_takes_it(world, capsys):  # noqa: F811
    decision(world, key="which-herb")
    leave(world, "1", "You decide.")
    capsys.readouterr()
    assert world.main("--plain") == 0 and "Nothing waits for you." in capsys.readouterr().out
    play = Screenplay(world).until("Nothing waits").until("1 left to its author").until("q quit").press("u")
    play.until("Left to their authors").until("Name: which-herb").until("bring it back").press("1").until("Take it back?")
    play.until("[n] no").press("y").until("back on the list").until("q quit").press("q")
    assert play.end() == 0 and len(world.store.load().waiting) == 1 and told(world, capsys)[1]["results"] == []
    assert world.main("take", "which-herb", "I use mint") == 2 and "not left this entry to you" in capsys.readouterr().err
    leave(world, "1", "You decide.")
    capsys.readouterr()
    assert world.main("take", "which-herb", "I use mint") == 0
    words, doc = told(world, capsys)
    (row,) = doc["results"]
    assert not row["waits_for_you"] and "I use mint" in row["taken"] and LIMIT in row["note"] and "taken" in words
    assert ending(world, "which-herb")["kind"] == "delegated"
    play = Screenplay(world).until("q quit").press("u").until("Nothing left the list").until("Press a key").press(" ")
    assert play.until("q quit").press("q").end() == 0


def test_an_entry_that_was_taken_back_can_still_be_dropped_or_done(world):  # noqa: F811
    for key in ("dropped-one", "done-one"):
        with_commands(world, "true", key=key)
        (entry,) = world.store.load().waiting
        world.store.delegate(entry, person=False)
        world.store.take_back(world.load()[0])
        if key == "dropped-one":
            world.store.close_for_good(world.load()[0], "Too wet")
        else:
            world.store.done(world.load()[0], "Done by hand.", by_user=True)
    assert ending(world, "dropped-one")["kind"] == "dropped" and ending(world, "done-one")["kind"] == "done"


def test_you_could_decide_is_counted_for_its_author(world, monkeypatch, capsys):  # noqa: F811
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "asks-a-lot")
    decision(world, key="which-herb")
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    leave(world, "2", "You could already decide this.")
    words, doc = told(world, capsys)
    assert doc["could_have_decided"] == {"claude, session asks-a-lot": 1} and LIMIT in words
    assert "you could have made this choice without asking" in words and "1 by claude, session asks-a-lot" in words


@pytest.mark.parametrize("over", [
    {"kind": "sign"}, {"kind": "sign-in"}, {"steps": [{"say": "Touch the YubiKey when it blinks."}]},
    {"steps": [{"say": "Restart it.", "run": "sudo systemctl restart pump"}]}, {"why": "It asks for your password."},
    {"steps": None, "action": {"repo": "garden", "id": "gone", "params": {}}}])
def test_what_only_the_user_can_do_never_teaches_not_to_ask(world, capsys, over):  # noqa: F811
    entry = support.entry(**{"action": None, "steps": [{"say": "Go."}], **over})
    world.store.put(entries.from_input(entry))  # an action that cannot be read any more is refused by `add`
    play = Screenplay(world).until("q quit").press("\r").until("[m] not mine").press("m").until("[1] is not offered")
    play.until("back").press("1").until("[m] not mine").press("qq")
    assert play.end() == 0 and world.load()[0].delegated is None
    assert "This approves nothing" in leave(world, "2", "Find a way without me, or explain why it needs me.")
    words, doc = told(world, capsys)
    (row,) = doc["results"]
    assert row["find_another_way"] and not row["could_have_decided"] and doc["could_have_decided"] == {}
    assert "Find a way without the user, or explain why it needs the user. This approves nothing." in words
    assert "without asking" not in words and "choice" not in words


def test_a_readable_action_without_a_key_can_be_left(world, capsys):  # noqa: F811
    world.add()
    assert "The way back" in leave(world, "1", "You decide.")
    assert told(world, capsys)[1]["results"][0]["find_another_way"] is False


def test_a_secret_in_a_remark_is_masked(world, capsys):  # noqa: F811
    decision(world)
    play = Screenplay(world).until("q quit").press("\r").until("[m] not mine").press("m").until("[1] or [2]").press("1")
    play.until("add a remark").press("r").until("Your remark").press("password=hunter2hunter2\r").until("password [masked]")
    play.until("change the remark").press("y").until("Recorded").until("Press a key").press(" ").until("q quit")
    assert play.press("q").end() == 0 and "hunter2" not in json.dumps([world.owner.requests, world.owner.history])
    assert told(world, capsys)[1]["results"][0]["remark"] == "password [masked]"


def test_results_name_what_an_author_left_blank(world, capsys):  # noqa: F811
    world.add()
    next(iter(world.owner.requests.values()))["packet"]["reason"] = "<why>"
    capsys.readouterr()
    assert world.main("results", "--json") == 0
    (row,) = json.loads(capsys.readouterr().out)["results"]
    assert row["what"] == "incomplete" and row["note"].endswith("why")
    assert world.main("results") == 0 and "only you can fill it in" in capsys.readouterr().out
