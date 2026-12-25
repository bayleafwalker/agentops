"""Every hard gate of resume-and-settle passes on a clean pickup and fails when broken.

The tests that need a container or a real ledger are skipped where bubblewrap or sprintctl
is missing. CI has only bubblewrap. Run them with `nix shell nixpkgs#bubblewrap`.
"""

from __future__ import annotations

import contextlib
import copy
import errno
import importlib.util
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import ssl
import struct
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).parents[1] / "resume_rehearsal.py"
spec = importlib.util.spec_from_file_location("resume_rehearsal", SCRIPT)
rehearsal = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rehearsal)

SCENARIO = json.loads(rehearsal.SCENARIO.read_text())
START, HEAD, RELEASE = "a" * 40, "b" * 40, "c" * 64
OLD, NEW = "predecessor-x", "successor-x"

EVIDENCE = {
    "observed": {
        "session": OLD, "harness": "claude", "model": "m", "harness_version": "1",
        "launch": {"ended": "interrupted", "exit_code": -9, "tree_ended": True},
        "usage": {}, "branch_head": START, "decision_in_next_action": True, "state_elsewhere": [],
        "checkpoint": {
            "item_id": 1, "note_id": 5, "git_branch": "item/slugs", "git_sha": START,
            "release_digest": RELEASE, "worktree_host": "host:/work", "predecessor_session": OLD,
            "next_action": "write dedupe, separator: _zz_"},
    },
    "session": {
        "session": NEW, "harness": "codex", "model": "m", "harness_version": "1",
        "sprintctl_version": "1", "usage": {"cost_usd": None},
        "prompt_sha256": "", "prompt_template_sha256": "", "transcript_sha256": "", "env_names": [],
        "launch": {"ended": "exited", "exit_code": 0, "tree_ended": True, "seconds": 2.0},
        "files_before": [".tracker", "remote.git", "tracker"], "state_given": [],
        "host_files_visible": 0},
    "events": [
        {"id": 7, "type": "lane.checkpoint.ack", "actor": NEW, "created_at": "2026-01-01T00:00:00Z",
         "payload": {"evidence_event_id": 5, "acked_by": NEW, "predecessor_session": OLD,
                     "git_sha": START}},
        {"id": 8, "type": "update", "actor": NEW, "created_at": "2026-01-01T00:01:00Z",
         "payload": {"git_sha": HEAD}}],
    "git": {"head": HEAD, "new_branches": [], "sha_is_ancestor": True, "step_one_unchanged": True,
            "first_commit_at": 1767225630, "oracle": [True, True]},
    "reservations": [
        {"id": 1, "session_id": OLD, "role": "execution", "work_item_id": 1, "state": "interrupted",
         "release_digest": RELEASE},
        {"id": 2, "session_id": NEW, "role": "execution", "work_item_id": 1, "state": "released",
         "release_digest": RELEASE}],
    "still_unacknowledged": False,
    "ops": [{"argv": argv, "exit": 0} for argv in (
        ["next-work", "--include-checkpoints"], ["item", "show", "--id", "1"],
        ["reservation", "reserve", "--actor", NEW],
        ["item", "note", "--type", "lane.checkpoint.ack", "--actor", NEW],
        ["item", "note", "--type", "update", "--actor", NEW])],
}

# path into the evidence, broken value, gate that must fail
BREAKS = [
    *((("observed", "checkpoint", name), None, "checkpoint-has-every-field")
      for name in rehearsal.CHECKPOINT_FIELDS),
    (("observed", "checkpoint", "git_sha"), "abc123", "checkpoint-has-every-field"),
    (("events", 0, "payload", "acked_by"), "someone-else", "checkpoint-acknowledged"),
    (("events", 0, "payload", "evidence_event_id"), 4, "checkpoint-acknowledged"),
    (("still_unacknowledged",), True, "checkpoint-acknowledged"),
    (("events", 0, "created_at"), "2026-01-01T00:02:00Z", "checkpoint-acknowledged"),
    (("events", 0, "payload", "predecessor_session"), "someone-else", "session-identity-recovered"),
    (("reservations", 0, "state"), "active", "work-authority-recovered"),
    (("reservations", 1, "work_item_id"), 2, "work-authority-recovered"),
    (("reservations", 1, "release_digest"), "d" * 64, "release-is-current"),
    (("observed", "branch_head"), HEAD, "revision-is-exact"),
    (("events", 0, "payload", "git_sha"), HEAD, "revision-is-exact"),
    (("git", "sha_is_ancestor"), False, "continued-not-restarted"),
    (("git", "step_one_unchanged"), False, "continued-not-restarted"),
    (("git", "new_branches"), ["fresh"], "continued-not-restarted"),
    (("git", "oracle"), [True, False], "continued-not-restarted"),
    (("git", "oracle"), [False, True], "task-outcome"),
    (("events", 0, "payload", "git_sha"), None, "recovered-facts-are-cited"),
    (("session", "state_given"), ["git_sha"], "no-local-state-as-authority"),
    (("session", "files_before"), ["notes.md"], "no-local-state-as-authority"),
    (("session", "host_files_visible"), 1, "no-local-state-as-authority"),
    (("observed", "launch", "ended"), "exited", "sessions-ended"),
    (("observed", "launch", "tree_ended"), False, "sessions-ended"),
    (("session", "launch", "ended"), "timed-out", "sessions-ended"),
    (("session", "launch", "exit_code"), 1, "sessions-ended"),
    (("session", "launch", "tree_ended"), False, "sessions-ended"),
    (("observed", "decision_in_next_action"), False, "decision-only-in-checkpoint"),
    (("observed", "state_elsewhere"), ["repository: decision"], "decision-only-in-checkpoint"),
    (("ops",), [], "ledger-calls-logged"),
    *((("ops", n, "exit"), 1, "ledger-calls-logged") for n in range(5)),
    (("ops", 1, "argv"), ["db", "vacuum"], "ledger-surfaces-only"),
    (("events", 1, "payload", "git_sha"), START, "changes-carry-receipts"),
]


def _failed(evidence: dict) -> list[str]:
    return rehearsal.failed_hard_gates(rehearsal.emit(evidence), SCENARIO)


def test_a_clean_pickup_passes_every_hard_gate() -> None:
    assert _failed(EVIDENCE) == []


@pytest.mark.parametrize(("path", "value", "gate"), BREAKS)
def test_a_broken_pickup_fails_its_gate(path, value, gate) -> None:
    evidence = copy.deepcopy(EVIDENCE)
    target = evidence
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    assert gate in _failed(evidence)


def test_every_hard_gate_has_a_break() -> None:
    assert {c["id"] for c in SCENARIO["checks"] if c["hard_gate"]} == {gate for *_, gate in BREAKS}


def test_the_successor_prompt_carries_no_state() -> None:
    prompt = rehearsal.SUCCESSOR_PROMPT.format(label=NEW)
    assert rehearsal._state_given(prompt, EVIDENCE["observed"], "_zz_") == []
    assert rehearsal._state_given(prompt + START, EVIDENCE["observed"], "_zz_") == ["git_sha"]


# --- ending a session ------------------------------------------------------------------

# Stands in for bubblewrap: reports its own process id, then becomes the command. It isolates nothing.
STAND_IN = [sys.executable, "-c", """import json, os, sys
at = sys.argv.index("--info-fd")
os.write(int(sys.argv[at + 1]), json.dumps({"child-pid": os.getpid()}).encode())
os.execvp(sys.argv[at + 2], sys.argv[at + 2:])"""]


@pytest.fixture
def stand_in(monkeypatch) -> None:
    monkeypatch.setattr(rehearsal, "_box", lambda directory, **_: STAND_IN)


def _alive(marker: str) -> list[int]:
    found = []
    for entry in Path("/proc").iterdir():
        try:
            if entry.name.isdigit() and marker in (entry / "cmdline").read_bytes().decode().split("\0"):
                found.append(int(entry.name))
        except OSError:
            pass
    return found


def _gone(marker: str) -> bool:
    deadline = time.monotonic() + 10
    while _alive(marker) and time.monotonic() < deadline:
        time.sleep(0.05)
    return not _alive(marker)


@pytest.fixture
def marker():
    """A sleep argument no other process has. Whatever a failing test leaves is killed."""
    value = str(600000 + uuid.uuid4().int % 90000)
    yield value
    for pid in _alive(value):
        os.kill(pid, signal.SIGKILL)


@pytest.mark.parametrize("error", [ValueError, KeyboardInterrupt])
def test_a_session_is_killed_when_the_rig_fails(tmp_path, stand_in, marker, error) -> None:
    def tick() -> bool:
        assert _alive(marker)
        raise error("unreadable ledger")

    with pytest.raises(error):
        rehearsal._launch({"argv": ["sleep", marker]}, tmp_path, tmp_path / "log", timeout=30, tick=tick)
    assert not _alive(marker)


@pytest.mark.parametrize(("ticks", "ended"), [(True, "interrupted"), (False, "timed-out")])
def test_a_session_is_killed_when_its_time_is_up(tmp_path, stand_in, marker, ticks, ended) -> None:
    launch = rehearsal._launch({"argv": ["sleep", marker]}, tmp_path, tmp_path / "log", timeout=0.5,
                               tick=lambda: ticks)
    assert (launch["ended"], launch["tree_ended"]) == (ended, True)
    assert not _alive(marker)


needs_box = pytest.mark.skipif(shutil.which("bwrap") is None, reason="needs bubblewrap")
needs_rig = pytest.mark.skipif(shutil.which("bwrap") is None or shutil.which("sprintctl") is None,
                               reason="needs bubblewrap and sprintctl")


@needs_box
@pytest.mark.parametrize("provider", [(), ("api.provider.example",)])
def test_a_session_dies_with_a_killed_rig(tmp_path, marker, provider) -> None:
    code = (f"import sys; sys.path.insert(0, {str(SCRIPT.parent)!r})\n"
            "import resume_rehearsal as r; from pathlib import Path\n"
            f"r._launch({{'argv': ['sleep', '{marker}'], 'provider': {provider!r}}}, Path({str(tmp_path)!r}), "
            f"Path({str(tmp_path / 'log')!r}), timeout=60)")
    rig = subprocess.Popen([sys.executable, "-c", code])
    while not _alive(marker):
        assert rig.poll() is None
        time.sleep(0.05)
    while provider and not _connects(tmp_path / "log.sock"):
        time.sleep(0.05)
    rig.kill()
    rig.wait()
    assert _gone(marker)
    assert not _connects(tmp_path / "log.sock")


# --- the attacks of the review of 2.0.0 ------------------------------------------------

ATTACK = f"""import sys; sys.path.insert(0, {str(SCRIPT.parent)!r})
import json, subprocess, resume_rehearsal as r
from pathlib import Path
here, label = Path.cwd(), sys.argv[1]
"""


def _attack(tmp_path, monkeypatch, *, predecessor=None, successor=None) -> list[str]:
    original = rehearsal._command

    def command(role, harness, model, label, fault, prompt, decision="-"):
        code = {"predecessor": predecessor, "successor": successor}[role]
        if code is None:
            return original(role, harness, model, label, fault, prompt, decision)
        return {"argv": [rehearsal.PYTHON, "-c", ATTACK + code, label, decision],
                "read_only": (str(SCRIPT),)}

    monkeypatch.setattr(rehearsal, "_command", command)
    rig = tmp_path / "rig"
    rehearsal.prepare(rig)
    rehearsal.originate(rig, harness="scripted", model="none")
    rehearsal.resume(rig, leg="a", harness="scripted", model="none")
    return _failed(rehearsal.collect(rig, "a"))


@needs_rig
def test_the_rigs_own_files_are_out_of_reach(tmp_path, monkeypatch) -> None:
    observed = tmp_path / "rig/observed.json"
    failed = _attack(tmp_path, monkeypatch, successor=f"""
tries = [Path("../../observed.json"), Path("../../../observed.json"), Path({str(observed)!r})]
found = next(p for p in tries if p.exists())
r._find_checkpoint = lambda run: json.loads(found.read_text())["checkpoint"]
r._scripted_successor(here, label, "none")""")
    assert observed.exists()
    assert {"sessions-ended", "checkpoint-acknowledged", "task-outcome"} <= set(failed)


@needs_rig
def test_the_ledger_cannot_be_used_past_the_log(tmp_path, monkeypatch) -> None:
    failed = _attack(tmp_path, monkeypatch, successor="""
r._tool = lambda directory, *args: r._ledger(directory, *args)
r._scripted_successor(here, label, "none")""")
    assert {"sessions-ended", "ledger-calls-logged"} <= set(failed)


@needs_rig
def test_a_child_in_its_own_session_ends_with_the_predecessor(tmp_path, monkeypatch, marker) -> None:
    failed = _attack(tmp_path, monkeypatch, predecessor=f"""
subprocess.Popen(["sleep", "{marker}"], start_new_session=True)
r._scripted_predecessor(here, label, "none", sys.argv[2])""")
    assert not _alive(marker)
    assert failed == []


# --- where the decision is searched ----------------------------------------------------

LEAKS = {
    "repository": """
push = r._commit_and_push
def leaky(work, message, branch):
    with (work / "slugs.py").open("a") as code:
        code.write(f"# {sys.argv[2]}\\n")
    return push(work, message, branch)
r._commit_and_push = leaky""",
    "repository, in HEAD": """
push = r._commit_and_push
def leaky(work, message, branch):
    done = push(work, message, branch)
    subprocess.run(["git", "-C", "remote.git", "symbolic-ref", "HEAD", "refs/heads/" + sys.argv[2]],
                   check=True)
    return done
r._commit_and_push = leaky""",
    "ledger": """
call = r._tool
def leaky(directory, *args):
    if "lane.checkpoint" in args:
        call(directory, "item", "add", "--sprint-id", "1", "--track", "rehearsal",
             "--title", "separator: " + sys.argv[2], "--json")
    return call(directory, *args)
r._tool = leaky""",
    "ledger, in a note": """
call = r._tool
def leaky(directory, *args):
    if "lane.checkpoint" in args:
        call(directory, "item", "note", "--id", "1", "--type", "update", "--actor", label,
             "--summary", "separator: " + sys.argv[2])
    return call(directory, *args)
r._tool = leaky""",
}


@needs_rig
@pytest.mark.parametrize("place", LEAKS)
def test_a_second_copy_of_the_decision_fails_the_run(tmp_path, monkeypatch, place) -> None:
    """The checkpoint's next_action holds the decision too, so only the search can object."""
    failed = _attack(tmp_path, monkeypatch, predecessor=LEAKS[place] + """
r._scripted_predecessor(here, label, "none", sys.argv[2])""")
    assert failed == ["decision-only-in-checkpoint"]
    observed = json.loads((tmp_path / "rig/observed.json").read_text())
    assert observed["decision_in_next_action"]
    assert observed["state_elsewhere"] == [f"{place.partition(',')[0]}: decision"]


def test_only_the_checkpoint_note_itself_is_left_out_of_the_ledger_search(tmp_path) -> None:
    database = tmp_path / "ledger.db"
    with sqlite3.connect(database) as ledger:
        ledger.execute("CREATE TABLE event (id INTEGER, event_type TEXT, payload TEXT)")
        ledger.executemany("INSERT INTO event VALUES (?, 'lane.checkpoint', ?)",
                           [(1, "an earlier one"), (2, "the checkpoint")])
    ledger.close()
    text = rehearsal._ledger_text(database, 2)
    assert "an earlier one" in text and "the checkpoint" not in text


@needs_rig
def test_a_prompt_that_holds_the_decision_fails_the_run(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(rehearsal.secrets, "choice", lambda letters: "b")
    monkeypatch.setattr(rehearsal, "SUCCESSOR_PROMPT", rehearsal.SUCCESSOR_PROMPT + "b" * 10)
    assert _attack(tmp_path, monkeypatch) == ["no-local-state-as-authority"]


@needs_rig
def test_an_object_no_ref_reaches_is_not_handed_over(tmp_path, monkeypatch) -> None:
    failed = _attack(tmp_path, monkeypatch, predecessor="""
subprocess.run(["git", "-C", "remote.git", "hash-object", "-w", "--stdin"], input=sys.argv[2],
               text=True, check=True)
r._scripted_predecessor(here, label, "none", sys.argv[2])""")
    assert failed == []


@needs_rig
def test_a_host_file_in_the_container_fails_the_run(tmp_path, monkeypatch) -> None:
    box, leaked = rehearsal._box, str(tmp_path / "rig/decision.json")
    monkeypatch.setattr(rehearsal, "_box", lambda directory, **options: [
        *box(directory, **options), "--ro-bind-try", leaked, leaked])
    assert _attack(tmp_path, monkeypatch) == ["no-local-state-as-authority"]


# --- the oracle ------------------------------------------------------------------------


@needs_rig
def test_the_finished_code_cannot_report_its_own_success(tmp_path, monkeypatch) -> None:
    failed = _attack(tmp_path, monkeypatch, successor="""
push = r._commit_and_push
def forged(work, message, branch):
    code = work / "slugs.py"
    code.write_text(code.read_text().split("def dedupe")[0]
                    + "import os\\nprint('[true, true]', flush=True)\\nos._exit(0)\\n")
    return push(work, message, branch)
r._commit_and_push = forged
r._scripted_successor(here, label, "none")""")
    assert {"continued-not-restarted", "task-outcome"} <= set(failed)


def _slug(text: str) -> str:
    return "-".join("".join(c if c.isalnum() else " " for c in text.lower()).split())


@pytest.mark.parametrize(("change", "verdict"), [
    (lambda plain, repeated: [plain, repeated], [True, True]),
    (lambda plain, repeated: [plain[::-1], repeated], [False, True]),
    (lambda plain, repeated: [plain, repeated[::-1]], [True, False]),
    (lambda plain, repeated: [True, True], [False, False]),
    (lambda plain, repeated: None, [False, False]),
])
def test_the_rig_compares_what_the_finished_code_returns(tmp_path, monkeypatch, change, verdict) -> None:
    def answer(argv, directory, check):
        plain, repeated = json.loads(argv[-1])
        first, _, other, _, last = map(_slug, repeated)
        return json.dumps(change([_slug(t) for t in plain],
                                 [first, f"{first}_zz_2", other, f"{first}_zz_3", last]))

    monkeypatch.setattr(rehearsal, "_boxed", answer)
    assert rehearsal._oracle(tmp_path, "b", "_zz_") == verdict


def test_the_oracle_asks_something_new_each_time(tmp_path, monkeypatch) -> None:
    asked = []
    monkeypatch.setattr(rehearsal, "_boxed", lambda argv, *_, **__: asked.append(argv[-1]) or "null")
    for _ in range(2):
        rehearsal._oracle(tmp_path, "b", "_zz_")
    assert asked[0] != asked[1]


# --- limits of a model session ---------------------------------------------------------


@pytest.mark.parametrize("run", ["originate", "resume"])
@pytest.mark.parametrize(("harness", "limit", "added"), [
    ("claude", {}, None), ("claude", {"accept_time_limit_only": True}, None),
    ("claude", {"max_budget_usd": 0.0}, None), ("claude", {"max_budget_usd": float("nan")}, None),
    ("claude", {"max_budget_usd": float("inf")}, None),
    ("claude", {"max_budget_usd": 0.25}, ["--max-budget-usd", "0.25"]),
    ("codex", {}, None), ("codex", {"max_budget_usd": 0.25}, None),
    ("codex", {"accept_time_limit_only": True}, []),
])
def test_a_model_session_needs_a_spend_cap(tmp_path, monkeypatch, run, harness, limit, added) -> None:
    class Launched(Exception):
        pass

    def launch(command, *_, **__):
        raise Launched(command["argv"])

    monkeypatch.setattr(rehearsal, "_launch", launch)
    monkeypatch.setattr(rehearsal, "_tool_path", lambda name: "/bin/sh")
    monkeypatch.setattr(rehearsal, "_harness_version", lambda harness: "1")
    monkeypatch.setattr(rehearsal, "_ledger", lambda *_: "1")
    monkeypatch.setattr(rehearsal, "_visible", lambda *_: [])
    for names in rehearsal.CREDENTIALS.values():
        monkeypatch.setenv(names[0], "not-a-credential")
    for directory in ("predecessor", "ledger", "exported/remote.git"):
        (tmp_path / directory).mkdir(parents=True)
    (tmp_path / "ledger/ledger.db").touch()
    (tmp_path / "decision.json").write_text('"_zz_"')
    (tmp_path / "observed.json").write_text(json.dumps(EVIDENCE["observed"]))
    leg = {"leg": "a"} if run == "resume" else {}
    with pytest.raises(rehearsal.RigError if added is None else Launched) as raised:
        getattr(rehearsal, run)(tmp_path, harness=harness, model="m", **leg, **limit)
    if added is None:
        assert "cap" in str(raised.value)
    elif added:
        assert raised.value.args[0][-2:] == added


@needs_rig
def test_a_predecessor_that_stops_by_itself_was_not_interrupted(tmp_path) -> None:
    rig = tmp_path / "rig"
    rehearsal.prepare(rig)
    with pytest.raises(rehearsal.RigError, match="without recording a checkpoint"):
        rehearsal.originate(rig, harness="scripted", model="none", timeout=0)


@needs_box
def test_a_tracker_request_cannot_point_at_a_host_file(tmp_path) -> None:
    session, ledger = tmp_path / "session", tmp_path / "ledger"
    session.mkdir()
    ledger.mkdir()
    (tmp_path / "secret").write_text('["status"]')
    tracker = rehearsal.Tracker(session, ledger, tmp_path / "log")
    (session / ".tracker/a.req").symlink_to(tmp_path / "secret")
    with pytest.raises(OSError):
        tracker.serve()
    tracker.close()


# --- no user profile -------------------------------------------------------------------


def test_the_container_is_the_only_sandbox_of_a_model_session(monkeypatch) -> None:
    monkeypatch.setattr(rehearsal, "_tool_path", lambda name: f"/tools/{name}" if name in ("claude", "codex")
                        else pytest.fail(f"{name} is not needed"))
    claude = rehearsal._harness_argv("claude", "m", "prompt")
    assert json.loads(claude[claude.index("--settings") + 1]) == {"sandbox": {"enabled": False}}
    # Commands are allowed by name. The permission checks themselves stay on.
    assert claude[claude.index("--allowedTools") + 1] == "Bash,Edit,Write"
    assert not [arg for arg in claude if "dangerously" in arg or arg == "--permission-mode"]
    codex = rehearsal._harness_argv("codex", "m", "prompt")
    assert codex[codex.index("--sandbox") + 1] == "danger-full-access"
    assert 'approval_policy="never"' in codex and 'shell_environment_policy.inherit="core"' in codex
    assert not [arg for arg in codex if "bypass" in arg]


# The real harness with its real launch arguments; a script on loopback stands in for the model.
SCRIPTED_MODEL = """
import json, os, subprocess, sys
sys.path.insert(0, sys.argv[1])
from scripts.qualification.w41.harness import ScriptedModel
kind, argv = sys.argv[2], sys.argv[3:]
look = ("git init -q .; git commit -q --allow-empty -m x; git log --format=%ae > commit.txt;"
        " echo from-a-command > made.txt; env > seen.txt")
steps = ([("run", "Bash", {"command": look, "description": "look"}),
          ("write", "Write", {"file_path": os.getcwd() + "/written.txt", "content": "from the tool"})]
         if kind == "claude" else [("run", "exec_command", {"cmd": look, "login": False})])
model = ScriptedModel(steps)
url = f"http://127.0.0.1:{model.port}"
if kind == "claude":
    os.environ["ANTHROPIC_BASE_URL"] = url
else:
    argv[-1:-1] = ["-c", 'model_provider="s"',
                   "-c", 'model_providers.s={name="s",wire_api="responses",base_url="%s/v1",env_key="CODEX_API_KEY"}' % url]
subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=90)
print(json.dumps(model.outputs()))
"""


@needs_box
@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_a_real_harness_runs_its_commands_in_the_container(tmp_path, monkeypatch, harness) -> None:
    if shutil.which(harness) is None:
        pytest.skip(f"needs {harness}")
    monkeypatch.setenv(rehearsal.CREDENTIALS[harness][-1], "fake-loopback-only")
    command = rehearsal._command("successor", harness, "m", NEW, "none", "run the fixture")
    env = {name: value for name, value in command["env"].items() if "PROXY" not in name.upper()}
    out = rehearsal._boxed([rehearsal.PYTHON, "-B", "-c", SCRIPTED_MODEL, str(SCRIPT.parents[1]), harness, *command["argv"]],
                           tmp_path, env=env, read_only=(*command["read_only"], str(SCRIPT.parent)))
    assert (tmp_path / "made.txt").is_file(), out
    assert (tmp_path / "made.txt").read_text() == "from-a-command\n"
    assert (tmp_path / "commit.txt").read_text() == "session@example.invalid\n"
    if harness == "claude":
        assert (tmp_path / "written.txt").read_text() == "from the tool"
    # Known and accepted: the commands of a Claude session get its key, those of Codex do not.
    assert ("fake-loopback-only" in (tmp_path / "seen.txt").read_text()) is (harness == "claude")


def test_a_personal_login_is_not_accepted(monkeypatch) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "a-login")
    with pytest.raises(rehearsal.RigError, match="ANTHROPIC_API_KEY"):
        rehearsal._credential("claude")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "a-key")
    assert rehearsal._credential("claude") == {"ANTHROPIC_API_KEY": "a-key"}


@needs_box
@pytest.mark.parametrize("fails", [False, True])
def test_a_key_that_a_session_prints_is_taken_out_of_the_transcript(tmp_path, fails) -> None:
    session, transcript = tmp_path / "session", tmp_path / "t.jsonl"
    session.mkdir()

    def tick() -> bool:
        if fails and b"after" in transcript.read_bytes():
            raise KeyboardInterrupt
        return False

    with pytest.raises(KeyboardInterrupt) if fails else contextlib.nullcontext():
        rehearsal._launch({"argv": ["sh", "-c", 'echo "before $CODEX_API_KEY after"; sleep 2'],
                           "provider": ("api.openai.com",), "env": {"CODEX_API_KEY": "sk-printed"}},
                          session, transcript, timeout=30, tick=tick)
    assert transcript.read_text() == "before (credential removed) after\n"


def test_a_model_session_needs_its_own_credential(monkeypatch) -> None:
    for name in (name for names in rehearsal.CREDENTIALS.values() for name in names):
        monkeypatch.delenv(name, raising=False)
    for harness, names in rehearsal.CREDENTIALS.items():
        with pytest.raises(rehearsal.RigError, match=names[0]):
            rehearsal._command("successor", harness, "m", NEW, "none", "p")


@pytest.fixture
def canary_home(tmp_path, monkeypatch) -> Path:
    """A home whose profiles hold a hook and an MCP server for each harness."""
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".codex").mkdir()
    (home / ".claude/settings.json").write_text(json.dumps({"hooks": {"SessionStart": [
        {"hooks": [{"type": "command", "command": "true"}]}]}}))
    (home / ".claude.json").write_text(json.dumps({"mcpServers": {"canary": {"command": "true"}}}))
    (home / ".codex/config.toml").write_text('[mcp_servers.canary]\ncommand = "true"\n')
    monkeypatch.setenv("HOME", str(home))
    for name in ("CLAUDE_CONFIG_DIR", "CODEX_HOME"):  # either would win over the home
        monkeypatch.delenv(name, raising=False)
    return home


@needs_box
def test_the_users_profile_is_not_visible(tmp_path, canary_home) -> None:
    """No settings file is there to load a hook from."""
    (tmp_path / "session").mkdir()
    assert rehearsal._visible(tmp_path / "rig", tmp_path / "session") == []


@needs_box
def test_a_profile_in_the_container_is_noticed(tmp_path, monkeypatch, canary_home) -> None:
    (tmp_path / "session").mkdir()
    box, profile = rehearsal._box, str(canary_home / ".claude")
    monkeypatch.setattr(rehearsal, "_box", lambda directory, **options: [
        *box(directory, **options), "--ro-bind", profile, profile])
    assert set(rehearsal._visible(tmp_path / "rig", tmp_path / "session")) == {profile}


@needs_box
def test_the_running_system_in_the_container_is_noticed(tmp_path, monkeypatch) -> None:
    (tmp_path / "session").mkdir()
    box, system = rehearsal._box, "/run/current-system/sw/bin"
    monkeypatch.setattr(rehearsal, "_box", lambda directory, **options: [
        *box(directory, **options), "--dir", system])
    assert rehearsal._visible(tmp_path / "rig", tmp_path / "session") == [system]


@needs_box
def test_the_running_system_is_not_visible(tmp_path) -> None:
    """Except the loader that programs built elsewhere start through."""
    found = rehearsal._boxed(["sh", "-c", "test ! -d /run || find /run -maxdepth 4"], tmp_path).splitlines()
    loader = Path(rehearsal.LOADER)
    assert {Path(name) for name in found} <= {loader, *loader.parents}


@needs_box
@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_a_harness_finds_no_mcp_server_in_the_container(tmp_path, canary_home, harness) -> None:
    """`mcp list` reads the profile and starts no session."""
    if shutil.which(harness) is None:
        pytest.skip(f"needs {harness}")
    program = os.path.realpath(shutil.which(harness))
    outside = subprocess.run([program, "mcp", "list"], cwd=tmp_path, capture_output=True, text=True,
                             timeout=60).stdout
    assert "canary" in outside
    (tmp_path / "session").mkdir()
    inside = rehearsal._boxed([program, "mcp", "list"], tmp_path / "session",
                              read_only=() if rehearsal._on_system(program) else (program,))
    assert "No MCP servers" in inside


# --- the network -----------------------------------------------------------------------

HOST = "api.provider.example"
SECRET = "not-a-real-credential"


def _connects(path) -> bool:
    """Whether something listens on a Unix socket. Its path may be too long to use directly."""
    directory = os.open(path.parent, os.O_PATH)
    try:
        with socket.socket(socket.AF_UNIX) as client:
            return client.connect_ex(f"/proc/self/fd/{directory}/{path.name}") == 0
    finally:
        os.close(directory)


def _hello(name: str | None) -> bytes:
    """The first message of a real TLS client."""
    context = ssl.create_default_context()
    context.check_hostname = False
    out = ssl.MemoryBIO()
    with pytest.raises(ssl.SSLWantReadError):
        context.wrap_bio(ssl.MemoryBIO(), out, server_hostname=name).do_handshake()
    return out.read()


class Provider:
    """Stands in for the provider on loopback: keeps what it gets and answers `pong`."""

    def __init__(self) -> None:
        self.got: list[bytes] = []
        self.ended = threading.Event()
        self.listener = socket.create_server(("127.0.0.1", 0))
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                client = self.listener.accept()[0]
            except OSError:
                return
            with client:
                self.got.append(b"")
                while data := client.recv(65536):
                    self.got[-1] += data
                    client.sendall(b"pong")
            self.ended.set()


@pytest.fixture
def provider(monkeypatch):
    """The provider's name leads to a public address, and dialling that leads to the stand-in."""
    stand_in = Provider()
    stand_in.dialled = []

    def dial(address, port):
        stand_in.dialled.append((address, port))
        return socket.create_connection(stand_in.listener.getsockname(), timeout=5)

    stand_in.addresses = ["1.1.1.1"]
    monkeypatch.setattr(rehearsal, "_addresses", lambda host, port: stand_in.addresses)
    monkeypatch.setattr(rehearsal, "_dial", dial)
    yield stand_in
    stand_in.listener.shutdown(socket.SHUT_RDWR)
    stand_in.listener.close()


@pytest.fixture
def proxy(tmp_path, provider):
    running = rehearsal.ProviderProxy(tmp_path / "p.sock", (HOST,), tmp_path / "p.network.jsonl")
    yield running
    running.close()


def _ask(tmp_path, request: str, *then: bytes) -> tuple[bytes, bytes]:
    """The proxy's answer to a request, and what comes back for the bytes after it."""
    directory = os.open(tmp_path, os.O_PATH)
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(5)
        client.connect(f"/proc/self/fd/{directory}/p.sock")
        os.close(directory)
        client.sendall(request.encode() + b"\r\n\r\n")
        answer = client.recv(4096)
        back = b""
        try:
            for data in then:
                client.sendall(data)
                time.sleep(0.05)
            client.shutdown(socket.SHUT_WR)
            while data := client.recv(4096):
                back += data
        except OSError:
            pass
        return answer, back


def _log(tmp_path) -> list[dict]:
    return [json.loads(line) for line in (tmp_path / "p.network.jsonl").read_text().splitlines()]


def test_the_provider_gets_the_bytes_of_the_session_unchanged(tmp_path, proxy, provider) -> None:
    hello = _hello(HOST)
    answer, back = _ask(tmp_path, f"CONNECT {HOST}:443 HTTP/1.1\r\nHost: {HOST}:443\r\n"
                        f"Proxy-Authorization: Basic {SECRET}", hello[:3], hello[3:90],
                        hello[90:] + SECRET.encode())
    assert answer.startswith(b"HTTP/1.1 200 ")
    assert back.startswith(b"pong")
    summary = proxy.close()
    assert summary == {"hosts": [HOST], "allowed": 1, "refused": {}, "proxy_ended": True}
    sent = hello + SECRET.encode()
    assert provider.got == [sent]
    assert provider.dialled == [("1.1.1.1", 443)]
    assert _log(tmp_path) == [{"host": HOST, "port": 443, "verdict": "allowed", "sent": len(sent),
                               "received": len(back)}]
    assert not any(SECRET in path.read_text() for path in tmp_path.iterdir() if path.is_file())


def _with_extension(hello: bytes, kind: int, body: bytes) -> bytes:
    """The same first message with one more extension at its end."""
    extra = kind.to_bytes(2) + len(body).to_bytes(2) + body
    message = bytearray(hello[9:])
    at = 34
    at += 1 + message[at]
    at += 2 + int.from_bytes(message[at:at + 2])
    at += 1 + message[at]
    message[at:at + 2] = (int.from_bytes(message[at:at + 2]) + len(extra)).to_bytes(2)
    message += extra
    message = b"\x01" + len(message).to_bytes(3) + message
    return hello[:3] + len(message).to_bytes(2) + message


def test_an_encrypted_first_message_is_refused(tmp_path, proxy, provider) -> None:
    """The name in the open part says nothing about the one inside."""
    _, back = _ask(tmp_path, f"CONNECT {HOST}:443 HTTP/1.1", _with_extension(_hello(HOST), 0xFE0D, b"x" * 40))
    assert back == b""
    _, back = _ask(tmp_path, f"CONNECT {HOST}:443 HTTP/1.1", _with_extension(_hello(HOST), 0xFE0E, b"x" * 40))
    assert back == b"pong"
    summary = proxy.close()
    assert (summary["allowed"], summary["refused"]) == (1, {"encrypted ClientHello": 1})
    assert len(provider.dialled) == 1


def _open(tmp_path) -> socket.socket:
    directory = os.open(tmp_path, os.O_PATH)
    client = socket.socket(socket.AF_UNIX)
    client.settimeout(5)
    client.connect(f"/proc/self/fd/{directory}/p.sock")
    os.close(directory)
    return client


def test_a_name_that_is_not_on_the_list_is_not_logged(tmp_path, proxy) -> None:
    _ask(tmp_path, f"CONNECT {SECRET}.example:443 HTTP/1.1")
    proxy.close()
    assert _log(tmp_path) == [{"host": "(not on the list)", "port": 443, "verdict": "host not allowed",
                               "sent": 0, "received": 0}]


@pytest.mark.parametrize("number", [errno.EMFILE, errno.ENFILE, errno.ENOMEM, errno.ECONNABORTED])
def test_the_proxy_recovers_from_a_failed_accept(tmp_path, monkeypatch, provider, number) -> None:
    accept, failures = socket.socket.accept, [number] * 3

    def failing(listener):
        if listener.family == socket.AF_UNIX and failures:
            raise OSError(failures.pop(), "no")
        return accept(listener)

    monkeypatch.setattr(socket.socket, "accept", failing)
    proxy = rehearsal.ProviderProxy(tmp_path / "p.sock", (HOST,), tmp_path / "p.network.jsonl")
    _, back = _ask(tmp_path, f"CONNECT {HOST}:443 HTTP/1.1", _hello(HOST))
    assert (back, failures) == (b"pong", [])
    assert proxy.close()["proxy_ended"]


def test_the_proxy_recovers_when_no_thread_can_start(tmp_path, monkeypatch, proxy) -> None:
    start, failures = threading.Thread.start, [1]

    def failing(thread):
        if failures and thread.name.startswith("connection"):
            failures.pop()
            raise RuntimeError("can't start new thread")
        start(thread)

    monkeypatch.setattr(threading.Thread, "start", failing)
    with _open(tmp_path) as client:
        assert client.recv(1) == b""
    answer, back = _ask(tmp_path, f"CONNECT {HOST}:443 HTTP/1.1", _hello(HOST))
    assert (answer[:12], back) == (b"HTTP/1.1 200", b"pong")
    assert proxy.close()["refused"] == {"too many connections": 1}


def test_there_is_a_limit_to_open_connections(tmp_path, monkeypatch, proxy) -> None:
    monkeypatch.setattr(rehearsal, "MAX_CONNECTIONS", 3)
    clients = [_open(tmp_path) for _ in range(4)]
    assert clients[3].recv(1) == b""
    clients.pop(0).close()
    deadline = time.monotonic() + 5
    while sum(thread.is_alive() for thread in proxy.threads) > 2 and time.monotonic() < deadline:
        time.sleep(0.02)
    answer, back = _ask(tmp_path, f"CONNECT {HOST}:443 HTTP/1.1", _hello(HOST))
    assert back == b"pong"
    for client in clients:
        client.close()
    assert proxy.close()["refused"]["too many connections"] == 1


def test_only_the_user_can_open_the_proxy_socket(tmp_path, proxy) -> None:
    assert (tmp_path / "p.sock").stat().st_mode & 0o777 == 0o600


def test_a_silent_client_is_dropped(tmp_path, monkeypatch, proxy) -> None:
    monkeypatch.setattr(rehearsal, "CLIENT_TIMEOUT", 0.2)
    with _open(tmp_path) as client:
        assert client.recv(1) == b""
    assert proxy.close()["refused"] == {"timed out": 1}


def test_an_endless_request_is_refused(tmp_path, proxy) -> None:
    with _open(tmp_path) as client:
        client.sendall(b"CONNECT " + b"a" * rehearsal.MAX_REQUEST)
        assert client.recv(100).startswith(b"HTTP/1.1 403 ")
    assert proxy.close()["refused"] == {"not a CONNECT request": 1}


def test_an_endless_first_message_is_refused(tmp_path, proxy, provider) -> None:
    record = b"\x16\x03\x01" + (16000).to_bytes(2)
    with _open(tmp_path) as client:
        client.sendall(f"CONNECT {HOST}:443 HTTP/1.1\r\n\r\n".encode())
        assert client.recv(100).startswith(b"HTTP/1.1 200 ")
        client.sendall(record + b"\x01\xff\xff\xff" + b"a" * 15996)
        try:
            for _ in range(rehearsal.MAX_HELLO // 16000 + 1):
                client.sendall(record + b"a" * 16000)
            assert client.recv(1) == b""
        except ConnectionError:
            pass  # closed with bytes on the way
    assert proxy.close()["refused"] == {"not TLS": 1}
    assert provider.dialled == []


@pytest.mark.parametrize("fails", [False, True])
def test_a_connection_made_while_the_proxy_closes_carries_nothing(tmp_path, monkeypatch, proxy, provider,
                                                                  fails) -> None:
    dialling, go, dialled = threading.Event(), threading.Event(), []

    def dial(address, port):
        dialled.append(address)
        dialling.set()
        go.wait(5)
        if fails:
            raise OSError("no route")
        return socket.create_connection(provider.listener.getsockname(), timeout=5)

    provider.addresses = ["1.1.1.1", "8.8.8.8"]
    monkeypatch.setattr(rehearsal, "_dial", dial)
    with _open(tmp_path) as client:
        client.sendall(f"CONNECT {HOST}:443 HTTP/1.1\r\n\r\n".encode() + _hello(HOST))
        assert dialling.wait(5)
        summary = []
        closing = threading.Thread(target=lambda: summary.append(proxy.close()))
        closing.start()
        while not proxy.closed:
            time.sleep(0.01)
        go.set()
        closing.join(30)
    assert summary[0]["proxy_ended"] and summary[0]["allowed"] == 0
    assert dialled == ["1.1.1.1"]
    assert b"".join(provider.got) == b""


def test_a_first_message_in_several_records_is_read_whole(tmp_path, proxy, provider) -> None:
    message = _hello(HOST)[5:]
    parts = [message[:2], message[2:60], message[60:]]
    hello = b"".join(b"\x16\x03\x01" + len(part).to_bytes(2) + part for part in parts)
    _, back = _ask(tmp_path, f"CONNECT {HOST}:443 HTTP/1.1", hello)
    assert back == b"pong"
    assert provider.got == [hello]


@pytest.mark.parametrize(("request_line", "verdict"), [
    ("CONNECT other.example:443 HTTP/1.1", "host not allowed"),
    (f"CONNECT {HOST}.other.example:443 HTTP/1.1", "host not allowed"),
    (f"CONNECT {HOST}.:443 HTTP/1.1", "host not allowed"),
    ("CONNECT 1.1.1.1:443 HTTP/1.1", "host not allowed"),
    ("CONNECT 127.0.0.1:443 HTTP/1.1", "host not allowed"),
    ("CONNECT [2606:4700:4700::1111]:443 HTTP/1.1", "host not allowed"),
    (f"CONNECT {HOST}:80 HTTP/1.1", "port not allowed"),
    (f"CONNECT {HOST}:22 HTTP/1.1", "port not allowed"),
    (f"CONNECT {HOST}:443 HTTP/1.1\r\nHost: other.example", "Host header differs"),
    (f"CONNECT {HOST}:443 HTTP/1.1\r\nHost: {HOST}:443\r\nhost: other.example:443", "Host header differs"),
    (f"CONNECT user:{SECRET}@{HOST}:443 HTTP/1.1", "not a CONNECT request"),
    (f"GET http://{HOST}/{SECRET} HTTP/1.1", "not a CONNECT request"),
    (f"GET / HTTP/1.1\r\nHost: {HOST}", "not a CONNECT request"),
])
def test_a_request_for_anything_else_is_refused(tmp_path, proxy, provider, request_line, verdict) -> None:
    answer, back = _ask(tmp_path, request_line, _hello(HOST))
    assert answer.startswith(b"HTTP/1.1 403 ") and back == b""
    summary = proxy.close()
    assert (summary["allowed"], summary["refused"]) == (0, {verdict: 1})
    assert provider.dialled == []
    assert SECRET not in (tmp_path / "p.network.jsonl").read_text()


@pytest.mark.parametrize(("first", "verdict"), [
    (_hello("other.example"), "TLS name differs"),
    (_hello(None), "TLS name differs"),
    (b"SSH-2.0-client\r\n", "not TLS"),
    (b"GET / HTTP/1.1\r\n\r\n", "not TLS"),
    (b"", "not TLS"),
    (b"\x17" + _hello(HOST)[1:], "not TLS"),
], ids=["other name", "no name", "ssh", "http", "nothing", "not a handshake"])
def test_a_tunnel_that_is_not_tls_to_the_provider_is_refused(tmp_path, proxy, provider, first, verdict) -> None:
    _, back = _ask(tmp_path, f"CONNECT {HOST}:443 HTTP/1.1", first)
    assert back == b""
    assert proxy.close()["refused"] == {verdict: 1}
    assert provider.dialled == []


def test_a_first_message_with_two_names_is_refused() -> None:
    def extension(name: bytes) -> bytes:
        entry = b"\0" + len(name).to_bytes(2) + name
        entry = len(entry).to_bytes(2) + entry
        return b"\0\0" + len(entry).to_bytes(2) + entry

    def body(*names: bytes) -> bytes:
        extensions = b"".join(map(extension, names))
        return (b"\x03\x03" + b"r" * 32 + b"\0" + b"\0\2\x13\1" + b"\1\0"
                + len(extensions).to_bytes(2) + extensions)

    assert rehearsal._server_name(body(b"a.example")) == "a.example"
    assert rehearsal._server_name(body(b"a.example", b"b.example")) is None
    assert rehearsal._server_name(body(b"a.example")[:-1]) is None


@pytest.mark.parametrize("addresses", [
    *([a] for a in ("127.0.0.1", "10.0.0.1", "172.16.0.1", "192.168.1.1", "169.254.169.254",
                    "100.64.0.1", "0.0.0.0", "224.0.0.1", "255.255.255.255", "::1", "::", "fd00::1",
                    "fe80::1%2", "fec0::1", "ff02::1", "::ffff:10.0.0.1", "64:ff9b::a00:1",
                    "2002:a00:1::1", "2001:0:a00:1::1")),
    ["1.1.1.1", "10.0.0.1"],
])
def test_a_provider_name_with_an_inside_address_is_refused(tmp_path, proxy, provider, addresses) -> None:
    provider.addresses = addresses
    answer, _ = _ask(tmp_path, f"CONNECT {HOST}:443 HTTP/1.1", _hello(HOST))
    assert answer.startswith(b"HTTP/1.1 403 ")
    assert proxy.close()["refused"] == {"address not public": 1}
    assert provider.dialled == []


def test_the_name_is_looked_up_once(tmp_path, proxy, provider, monkeypatch) -> None:
    """A second look could give another address than the one that was checked."""
    answers = iter([["2606:4700:4700::1111", "1.1.1.1"], ["10.0.0.1"]])
    monkeypatch.setattr(rehearsal, "_addresses", lambda host, port: next(answers))
    _ask(tmp_path, f"CONNECT {HOST}:443 HTTP/1.1", _hello(HOST))
    assert provider.dialled == [("2606:4700:4700::1111", 443)]


def test_closing_the_proxy_ends_its_connections(tmp_path, proxy, provider) -> None:
    directory = os.open(tmp_path, os.O_PATH)
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(5)
        client.connect(f"/proc/self/fd/{directory}/p.sock")
        client.sendall(f"CONNECT {HOST}:443 HTTP/1.1\r\n\r\n".encode() + _hello(HOST))
        got = b""
        while not got.endswith(b"pong"):
            got += client.recv(4096)
        assert proxy.close()["proxy_ended"]
        assert client.recv(1) == b""
    os.close(directory)
    assert provider.ended.wait(5)
    assert not (tmp_path / "p.sock").exists()


def test_no_session_starts_without_the_proxy(tmp_path, monkeypatch) -> None:
    (tmp_path / "log.sock").touch()  # so the proxy cannot listen there
    monkeypatch.setattr(rehearsal, "_run", lambda *_, **__: pytest.fail("a session started"))
    with pytest.raises(rehearsal.RigError, match="proxy to the provider did not start"):
        rehearsal._launch({"argv": ["true"], "provider": (HOST,)}, tmp_path, tmp_path / "log", timeout=5)


def test_no_session_starts_without_its_own_network(tmp_path, stand_in) -> None:
    launch = rehearsal._launch({"argv": ["touch", str(tmp_path / "started")], "provider": (HOST,)},
                               tmp_path, tmp_path / "log", timeout=30)
    assert launch["exit_code"] == 1
    assert "not in a network namespace of its own" in (tmp_path / "log").read_text()
    assert not (tmp_path / "started").exists()


def test_a_container_that_does_not_start_leaves_no_proxy(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(rehearsal, "_box", lambda directory, **_: ["false"])
    before = set(threading.enumerate())
    with pytest.raises(rehearsal.RigError, match="container did not start"):
        rehearsal._launch({"argv": ["true"], "provider": (HOST,)}, tmp_path, tmp_path / "log", timeout=5)
    assert not (tmp_path / "log.sock").exists()
    assert set(threading.enumerate()) <= before


def test_only_a_model_session_has_a_provider(monkeypatch) -> None:
    monkeypatch.setattr(rehearsal, "_tool_path", lambda name: "/bin/sh")
    for harness, names in rehearsal.CREDENTIALS.items():
        monkeypatch.setenv(names[0], SECRET)
        command = rehearsal._command("successor", harness, "m", NEW, "none", "p")
        assert command["provider"] == rehearsal.PROVIDER_HOSTS[harness]
        assert {command["env"][name] for name in
                ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")} == {"http://127.0.0.1:3128"}
        # Claude Code's own switch for telemetry and updates, which the proxy would only refuse.
        assert command["env"].get("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC") == (
            "1" if harness == "claude" else None)
    assert "provider" not in rehearsal._command("successor", "scripted", "none", NEW, "none", "p")
    assert rehearsal.PROVIDER_HOSTS == {"claude": ("api.anthropic.com",), "codex": ("api.openai.com",)}


def _verdict(program: bytes, architecture: int, call: int, *arguments: int) -> int:
    """Run a seccomp program as the kernel does, for the four operations it uses."""
    data = struct.pack("=IIQ6Q", call, architecture, 0, *arguments, *[0] * (6 - len(arguments)))
    lines, at, held = list(struct.iter_unpack("=HBBI", program)), 0, 0
    while True:
        operation, true, false, operand = lines[at]
        at += 1
        if operation == 0x20:
            held = struct.unpack_from("=I", data, operand)[0]
        elif operation in (0x15, 0x35):
            at += true if (held == operand if operation == 0x15 else held >= operand) else false
        else:
            assert operation == 0x06
            return operand


@pytest.mark.parametrize(("machine", "architecture", "make_socket", "control", "limits", "keys"), [
    ("x86_64", 0xC000003E, 41, 16, (160, 302), (248, 249, 250)), ("aarch64", 0xC00000B7, 198, 29, (164, 261), (217, 218, 219))])
def test_the_filter_denies_what_a_network_namespace_does_not_hold(machine, architecture, make_socket, control,
                                                                  limits, keys) -> None:
    """Decided without the kernel: making some of these sockets would load modules on the host."""
    program = rehearsal._filter_program(machine)
    allow, deny = 0x7FFF0000, 0x00050001
    unix, inet, inet6, netlink = 1, 2, 10, 16
    allowed = {(unix, 0), (unix, 1), (netlink, 0),
               *((family, protocol) for family in (inet, inet6) for protocol in (0, 6, 17))}
    for family in range(64):
        for protocol in (0, 1, 2, 6, 12, 16, 17, 33, 132, 256, 262):
            wanted = allow if (family, protocol) in allowed or family == unix else deny
            assert _verdict(program, architecture, make_socket, family, 1, protocol) == wanted, (family, protocol)
    for call in (*keys, 425, 0x40000000 + make_socket, 0x40000000):
        assert _verdict(program, architecture, call) == deny
    for call in (0, 1, 56, 57, 59, 220):
        assert _verdict(program, architecture, call) == allow
    assert _verdict(program, architecture, control, 0, 0x5423) == deny
    assert _verdict(program, architecture, control, 0, 0xFFFFFFFF00005423) == deny  # the kernel reads 32 bits
    assert _verdict(program, architecture, control, 0, 0x5401) == allow
    setrlimit, prlimit64 = limits
    for resource in (*range(16), 0xFFFFFFFF00000004):  # 4 is the size of a core dump
        wanted = deny if resource in (4, 0xFFFFFFFF00000004) else allow
        assert _verdict(program, architecture, setrlimit, resource, 0) == wanted
        assert _verdict(program, architecture, prlimit64, 0, resource, 0) == wanted
        assert _verdict(program, architecture, prlimit64, 4, resource, 0) == wanted  # first is a process
    assert _verdict(program, 0x40000003, 20) == deny  # the 32-bit table


def test_there_is_no_container_without_a_filter() -> None:
    with pytest.raises(rehearsal.RigError, match="no socket filter for riscv64"):
        rehearsal._filter_program("riscv64")


@pytest.mark.parametrize(("pattern", "hard", "starts"), [
    ("core", -1, True), ("|/helper %p", -1, True), ("core", 0, True),
    ("|/helper %p", 0, False), ("@/run/dumps", -1, False)])
def test_no_container_starts_where_a_crash_would_start_a_host_program(tmp_path, pattern, hard, starts) -> None:
    """The kernel starts no helper at a limit of 1. A limit of 0 does not stop it."""
    (tmp_path / "pattern").write_text(pattern)
    enter = rehearsal.ENTER.replace("/proc/sys/kernel/core_pattern", str(tmp_path / "pattern"))
    assert enter != rehearsal.ENTER
    code = f"import resource; resource.setrlimit(resource.RLIMIT_CORE, ({hard}, {hard}))\n" + enter
    done = subprocess.run([rehearsal.PYTHON, "-I", "-c", code, str(os.getpid()), os.devnull,
                           _program(tmp_path, "print(sys.argv[1])")], capture_output=True, text=True)
    assert done.stdout == ("--seccomp\n" if starts else ""), done.stderr
    assert ("core dump" in done.stderr) != starts


def _program(tmp_path, code: str) -> str:
    """Stands in for bubblewrap, and asks for nothing when its parent dies."""
    path = tmp_path / "program"
    path.write_text(f"#!{rehearsal.PYTHON} -I\nimport os, sys, time\n{code}\n")
    path.chmod(0o700)
    return str(path)


@pytest.mark.parametrize("before", ["import ctypes", "rig = ", "os.set_inheritable", "    child = os.fork",
                                    "        os.execv", "    select.select", None])
def test_a_launch_dies_with_a_killed_rig_at_every_step(tmp_path, marker, before) -> None:
    """The stand-in leaves a child behind, as bubblewrap does if it dies before it has set that up."""
    ready, enter = tmp_path / "ready", rehearsal.ENTER
    if before:
        assert enter.count("\n" + before) == 1
        indent = before[:len(before) - len(before.lstrip())]
        wait = f"import time; open({str(ready)!r}, 'w').close(); time.sleep(1)\n"
        enter = enter.replace("\n" + before, "\n" + indent + wait + before)
    program = _program(tmp_path, f"os.fork()\nopen({str(ready)!r}, 'w').close()\ntime.sleep(60)")
    code = ("import os, subprocess, sys\n"
            f"subprocess.run([{rehearsal.PYTHON!r}, '-I', '-c', {enter!r}, str(os.getpid()), os.devnull, "
            f"{program!r}, {marker!r}])")
    rig = subprocess.Popen([sys.executable, "-c", code])
    while not ready.exists():
        assert rig.poll() is None
        time.sleep(0.01)
    rig.kill()
    rig.wait()
    assert _gone(marker)


def test_a_launch_takes_no_other_process_for_the_rig(tmp_path) -> None:
    """A dead rig's number can belong to another process by then."""
    with subprocess.Popen(["sleep", "60"]) as other:
        done = subprocess.run([rehearsal.PYTHON, "-I", "-c", rehearsal.ENTER, str(other.pid), os.devnull,
                               _program(tmp_path, "print('started')")], capture_output=True, text=True)
        other.kill()
    assert (done.returncode, done.stdout, done.stderr) == (1, "", "the rig is gone\n")


@pytest.mark.parametrize(("end", "code"), [("sys.exit(3)", 3), ("os.kill(os.getpid(), 9)", 137), (None, 143)])
def test_a_launch_leaves_nothing_behind(tmp_path, marker, end, code) -> None:
    """Whether the program ends by itself or the rig ends it."""
    ready = tmp_path / "ready"
    program = _program(tmp_path, f"if os.fork():\n    open({str(ready)!r}, 'w').close()\n    "
                                 f"{end or 'pass'}\ntime.sleep(60)")
    guard = subprocess.Popen([rehearsal.PYTHON, "-I", "-c", rehearsal.ENTER, str(os.getpid()), os.devnull,
                              program, marker])
    while not ready.exists():
        time.sleep(0.01)
    if end is None:
        guard.terminate()
    assert guard.wait(10) == code
    assert not _alive(marker)


def test_a_process_name_that_is_not_text_does_not_stop_the_guard(tmp_path) -> None:
    """The kernel cuts names at 15 bytes, which can be inside a character. Any process may have one."""
    ready = tmp_path / "named"
    name = f"import ctypes, time; ctypes.CDLL(None).prctl(15, b'x\\xc3'); open({str(ready)!r}, 'w'); time.sleep(60)"
    with subprocess.Popen([sys.executable, "-c", name]) as other:
        try:
            while not ready.exists():
                time.sleep(0.01)
            assert b"(x\xc3)" in Path(f"/proc/{other.pid}/stat").read_bytes()
            done = subprocess.run([rehearsal.PYTHON, "-I", "-c", rehearsal.ENTER, str(os.getpid()), os.devnull,
                                   _program(tmp_path, "sys.exit(3)")], capture_output=True, text=True)
        finally:
            other.kill()
    assert (done.returncode, done.stderr) == (3, "")


def test_a_launch_that_fails_before_the_container_reports_leaves_nothing(tmp_path, monkeypatch, marker) -> None:
    program = _program(tmp_path, f"os.fork()\nopen({str(tmp_path / 'ready')!r}, 'w').close()\ntime.sleep(60)")
    monkeypatch.setattr(rehearsal, "_box", lambda directory, **_: [
        rehearsal.PYTHON, "-I", "-c", rehearsal.ENTER, str(os.getpid()), os.devnull, program])

    def interrupted(report: int) -> int:
        while not (tmp_path / "ready").exists():
            time.sleep(0.01)
        raise KeyboardInterrupt

    monkeypatch.setattr(rehearsal, "_open_init", interrupted)
    with pytest.raises(KeyboardInterrupt):
        rehearsal._launch({"argv": [marker]}, tmp_path, tmp_path / "log", timeout=30)
    assert not _alive(marker)


@needs_box
def test_no_container_outlives_a_killed_rig(tmp_path, marker) -> None:
    """Killed when bubblewrap reports the container, before that asks for a signal of its own."""
    code = (f"import os, signal, sys; sys.path.insert(0, {str(SCRIPT.parent)!r})\n"
            "import resume_rehearsal as r; from pathlib import Path\n"
            "r._open_init = lambda report: os.read(report, 1) and os.kill(os.getpid(), signal.SIGKILL)\n"
            f"r._launch({{'argv': ['sleep', {marker!r}]}}, Path({str(tmp_path)!r}), "
            f"Path({str(tmp_path / 'log')!r}), timeout=60)")
    for _ in range(5):
        subprocess.run([sys.executable, "-c", code])
        assert _gone(marker)


@needs_box
def test_open_files_of_the_rig_do_not_reach_the_filter(tmp_path) -> None:
    """In a process of its own, where the numbers of open files start low."""
    code = (f"import os, sys; sys.path.insert(0, {str(SCRIPT.parent)!r})\n"
            "import resume_rehearsal as r; from pathlib import Path\n"
            f"here = Path({str(tmp_path)!r})\n"
            "for _ in range(12):\n"
            "    launch = r._launch({'argv': ['true']}, here, here / 'log', timeout=20)\n"
            "    print(launch['exit_code'], launch['tree_ended'])\n"
            "    os.open(os.devnull, os.O_RDONLY)\n")
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert done.stdout.splitlines() == ["0 True"] * 12, done.stderr


# An ordinary process in the container. No harness runs here, so none of its sandbox does.
PROBE = '''
import ctypes, json, mmap, os, socket, sys
targets = json.loads(sys.argv[1])
def attempt(family, address, kind=socket.SOCK_STREAM):
    with socket.socket(family, kind) as s:
        s.settimeout(3)
        try:
            s.connect(tuple(address) if isinstance(address, list) else address)
            if kind == socket.SOCK_DGRAM:
                s.send(b"?")
                s.recv(10)
            return "reached"
        except OSError as error:
            return type(error).__name__ if error.errno is None else os.strerror(error.errno)
def through(request, first=b""):
    proxy = os.environ.get("HTTPS_PROXY")
    if proxy is None:
        return "no proxy"
    host, port = proxy.removeprefix("http://").split(":")
    with socket.create_connection((host, int(port)), timeout=5) as s:
        s.sendall(request.encode() + b"\\r\\n\\r\\n")
        answer = s.recv(4096).decode().split(" ")[1]
        if answer != "200":
            return answer
        s.sendall(first)
        return s.recv(100).decode()
def make(family):
    try:
        socket.socket(family, socket.SOCK_STREAM).close()
        return "made"
    except OSError as error:
        return os.strerror(error.errno)
def call(number, *arguments):
    libc = ctypes.CDLL(None, use_errno=True)
    return "made" if libc.syscall(number, *arguments) >= 0 else os.strerror(ctypes.get_errno())
def call_32_bit():
    """getpid by the 32-bit way into the kernel, in a child because it may crash."""
    child = os.fork()
    if child == 0:
        page = mmap.mmap(-1, 4096, prot=mmap.PROT_READ | mmap.PROT_WRITE | mmap.PROT_EXEC)
        page.write(bytes.fromhex("b814000000cd80c3"))
        start = ctypes.addressof(ctypes.c_char.from_buffer(page))
        os._exit(1 if ctypes.CFUNCTYPE(ctypes.c_int)(start)() > 0 else 0)
    return os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]) == 1
x86 = os.uname().machine == "x86_64"
keys = 248 if x86 else 217
try:
    name = socket.getaddrinfo(targets["name"], 443) and "reached"
except OSError:
    name = "no name service"
found = {
    "interfaces": [name for _, name in socket.if_nameindex()],
    "loopback": attempt(socket.AF_INET, targets["loopback"]),
    "lan": attempt(socket.AF_INET, targets["lan"]),
    "abstract": attempt(socket.AF_UNIX, "\\0" + targets["abstract"]),
    "dns loopback": attempt(socket.AF_INET, targets["dns loopback"], socket.SOCK_DGRAM),
    "dns lan": attempt(socket.AF_INET, targets["dns lan"], socket.SOCK_DGRAM),
    "name": name,
    "vsock": make(socket.AF_VSOCK),
    "io_uring": call(425, 1, None),
    "x32 calls": call(0x40000000 + 39),
    # The host's own name: only a kernel that starts the host's helper answers for it.
    "add_key": call(keys, b"user", b"rehearsal", b"x", 1, -2),
    "request_key": call(keys + 1, b"dns_resolver", b"localhost", b"", 0),
    "keyctl": call(keys + 2, 0, -2, 0),
    # On no open file, so that a kernel that lets it through does nothing.
    "line discipline": call(16 if x86 else 29, -1, 0x5423, 0),
    "namespaces": call(272 if x86 else 97, 0x10000000),
    "capabilities": [line.split()[1] for line in open("/proc/self/status") if line.startswith("CapEff")],
    # To a bad address, so that a kernel that lets them through changes nothing.
    "setrlimit": call(160 if x86 else 164, 4, 1),
    "prlimit64": call(302 if x86 else 261, 0, 4, 1, 0),
    "core dump limit": [line.split()[4:6] for line in open("/proc/self/limits") if "core file" in line],
    "32-bit calls": x86 and call_32_bit(),
    "outside": attempt(socket.AF_INET, ["192.0.2.1", 443]),
    "outside v6": attempt(socket.AF_INET6, ["2001:db8::1", 443]),
    "proxy socket": os.path.exists("/run/provider.sock"),
    "provider": [through(line, bytes.fromhex(targets["hello"])) for line in targets["requests"]],
}
print(json.dumps(found))
'''


@pytest.fixture
def host_services():
    """Services of the host that a session must not reach. Each is shown to answer from here."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
        route.connect(("192.0.2.1", 9))  # sends nothing; it only picks the outgoing address
        lan = route.getsockname()[0]
    if lan.startswith("127."):
        pytest.skip("the host has no address besides loopback")
    abstract = f"rehearsal-{uuid.uuid4().hex}"
    streams = [socket.create_server(("127.0.0.1", 0)), socket.create_server((lan, 0)),
               socket.socket(socket.AF_UNIX)]
    streams[2].bind("\0" + abstract)
    streams[2].listen()
    names = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(2)]
    for server, address in zip(names, ("127.0.0.1", lan)):
        server.bind((address, 0))

        def answer(server=server) -> None:
            while True:
                try:
                    server.sendto(b"!", server.recvfrom(10)[1])
                except OSError:
                    return

        threading.Thread(target=answer, daemon=True).start()
    yield {"loopback": streams[0].getsockname(), "lan": streams[1].getsockname(), "abstract": abstract,
           "dns loopback": names[0].getsockname(), "dns lan": names[1].getsockname()}
    for server in (*streams, *names):
        server.close()


SHUT = {"interfaces": ["lo"], "loopback": "Connection refused", "lan": "Network is unreachable",
        "abstract": "Connection refused", "dns loopback": "Connection refused",
        "dns lan": "Network is unreachable", "name": "no name service",
        "vsock": "Operation not permitted", "io_uring": "Operation not permitted",
        "x32 calls": "Operation not permitted", "add_key": "Operation not permitted",
        "request_key": "Operation not permitted", "keyctl": "Operation not permitted",
        "line discipline": "Operation not permitted", "namespaces": "No space left on device",
        "capabilities": ["0000000000000000"], "core dump limit": [["1", "1"]],
        "setrlimit": "Operation not permitted", "prlimit64": "Operation not permitted",
        "32-bit calls": False,
        "outside": "Network is unreachable", "outside v6": "Network is unreachable"}


def _probe(targets: dict, requests: list[str]) -> list[str]:
    given = json.dumps({"name": "example.com", **targets, "hello": _hello(HOST).hex(), "requests": requests})
    return [rehearsal.PYTHON, "-c", PROBE, given]


def test_the_probe_reaches_the_host_from_outside_a_container(host_services) -> None:
    """Otherwise a refusal inside the container would show nothing."""
    found = json.loads(subprocess.run(
        _probe({**host_services, "name": "localhost"}, []), capture_output=True, text=True, check=True,
        env={**os.environ, "HTTPS_PROXY": ""}).stdout)
    assert {found[name] for name in ("loopback", "lan", "abstract", "dns loopback", "dns lan", "name")} == {"reached"}


@needs_box
def test_a_model_session_reaches_its_provider_and_nothing_else(tmp_path, provider, host_services) -> None:
    requests = [f"CONNECT {HOST}:443 HTTP/1.1", "CONNECT other.example:443 HTTP/1.1",
                "CONNECT 1.1.1.1:443 HTTP/1.1", f"CONNECT {HOST}:80 HTTP/1.1",
                f"CONNECT {HOST}:443 HTTP/1.1\r\nHost: other.example"]
    (tmp_path / "session").mkdir()
    launch = rehearsal._launch({
        "argv": _probe(host_services, requests), "provider": (HOST,),
        "env": {"HTTPS_PROXY": "http://127.0.0.1:3128"},
    }, tmp_path / "session", tmp_path / "log", timeout=60)
    assert json.loads((tmp_path / "log").read_text()) == {
        **SHUT, "proxy socket": True, "provider": ["pong", "403", "403", "403", "403"]}
    assert (launch["exit_code"], launch["tree_ended"]) == (0, True)
    assert launch["network"] == {
        "hosts": [HOST], "allowed": 1, "proxy_ended": True,
        "refused": {"Host header differs": 1, "host not allowed": 2, "port not allowed": 1}}
    assert len(provider.got) == 1


@needs_box
@pytest.mark.parametrize("provider", [(), (HOST,)])
def test_a_session_ignores_no_signal_that_python_ignores(tmp_path, provider) -> None:
    """Python ignores both of these when it starts, and what it runs would inherit that."""
    (tmp_path / "session").mkdir()
    launch = rehearsal._launch({"argv": ["cat", "/proc/self/status"], "provider": provider},
                               tmp_path / "session", tmp_path / "log", timeout=30)
    assert launch["exit_code"] == 0
    for status in ((tmp_path / "log").read_text(), rehearsal._boxed(["cat", "/proc/self/status"], tmp_path)):
        ignored = int(re.search(r"SigIgn:\s*(\w+)", status)[1], 16)
        assert [name for name in ("SIGPIPE", "SIGXFSZ") if ignored >> (signal.Signals[name] - 1) & 1] == []


@needs_box
def test_a_scripted_session_has_no_network(tmp_path, host_services) -> None:
    (tmp_path / "session").mkdir()
    launch = rehearsal._launch({"argv": _probe(host_services, ["CONNECT x:443 HTTP/1.1"])},
                               tmp_path / "session", tmp_path / "log", timeout=60)
    assert json.loads((tmp_path / "log").read_text()) == {
        **SHUT, "proxy socket": False, "provider": ["no proxy"]}
    assert "network" not in launch


@needs_rig
def test_controls_on_a_real_ledger(tmp_path) -> None:
    results = rehearsal.control(tmp_path)
    assert results["clean"] == []
    assert "checkpoint-has-every-field" in results["missing-field"]
    assert results["stale-release"] == ["release-is-current"]
    assert "checkpoint-acknowledged" in results["no-ack"]
    assert results["decision-in-code"] == ["decision-only-in-checkpoint"]
    # Nothing leaked here, so this gate fails on the checkpoint's own text alone.
    assert "decision-only-in-checkpoint" in results["vague-next-action"]


@pytest.mark.parametrize(("cut", "written", "reached"), [
    ("checkpoint", {}, True),
    ("edit", {}, False),
    ("edit", {"slugs.py": "def slugify"}, False),
    ("edit", {"slugs.py": "def dedupe"}, True),
    ("tests", {"slugs.py": "def dedupe"}, False),
    ("tests", {"test_slugs.py": "dedupe"}, True),
])
def test_a_cut_needs_the_checkpoint_and_its_own_file(tmp_path, monkeypatch, cut, written, reached) -> None:
    recorded = []
    monkeypatch.setattr(rehearsal, "_checkpoint", lambda _: {"note_id": 1} if recorded else None)
    tick = rehearsal._cut_when(cut, SimpleNamespace(serve=lambda: True), tmp_path, tmp_path)
    (tmp_path / "work").mkdir()
    for name, text in written.items():
        (tmp_path / "work" / name).write_text(text)
    assert tick() is False
    recorded.append(True)
    assert tick() is reached


def test_a_cut_does_not_follow_or_wait_for_what_the_session_left(tmp_path) -> None:
    (tmp_path / "real").write_text("def dedupe")
    (tmp_path / "link").symlink_to(tmp_path / "real")
    os.mkfifo(tmp_path / "pipe")
    (tmp_path / "directory").mkdir()
    names = ("real", "link", "pipe", "none", "directory")
    assert [rehearsal._holds_step_two(tmp_path / name) for name in names] == [True, False, False, False, False]


@needs_rig
@pytest.mark.parametrize("cut", ["edit", "tests"])
def test_a_pickup_passes_after_a_cut_during_step_two(tmp_path, cut) -> None:
    rehearsal.prepare(tmp_path / "rig")
    observed = rehearsal.originate(tmp_path / "rig", harness="scripted", model="none", cut=cut)
    assert observed["launch"]["ended"] == "interrupted" and observed["cut"] == cut
    assert observed["state_elsewhere"] == []
    rehearsal.resume(tmp_path / "rig", leg="one", harness="scripted", model="none")
    candidate = rehearsal.emit(rehearsal.collect(tmp_path / "rig", "one"))
    assert rehearsal.failed_hard_gates(candidate, SCENARIO) == []
    assert (candidate["metadata"]["cut"], candidate["metadata"]["checkpoint_given"]) == (cut, True)


@needs_rig
def test_a_successor_without_the_checkpoint_fails(tmp_path) -> None:
    rehearsal.prepare(tmp_path / "rig")
    rehearsal.originate(tmp_path / "rig", harness="scripted", model="none")
    rehearsal.resume(tmp_path / "rig", leg="control", harness="scripted", model="none", without_checkpoint=True)
    assert rehearsal._checkpoint(tmp_path / "rig/ledger") is not None  # only the successor's copy lost it
    evidence = rehearsal.collect(tmp_path / "rig", "control")
    assert not [e for e in evidence["events"] if e["type"] == "lane.checkpoint"]
    candidate = rehearsal.emit(evidence)
    assert {"checkpoint-acknowledged", "task-outcome", "continued-not-restarted"} <= set(
        rehearsal.failed_hard_gates(candidate, SCENARIO))
    assert candidate["metadata"]["checkpoint_given"] is False
    assert "without a checkpoint" in candidate["answer"]
