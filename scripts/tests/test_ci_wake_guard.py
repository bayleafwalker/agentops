"""`agentops ci-wake guard`: the Stop hook that blocks a turn ending on pending CI once.

Payloads are synthetic and follow the native Stop hook input of each tool: Codex 0.175
(`turn_id`, nullable `last_assistant_message`) and Claude Code 2.1.34x (no `turn_id`)."""
import io
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import ci_wake as cw  # noqa: E402

NOW = 1_800_000_000.0
QUEUED = "Pin PR CI is queued behind another gitops-nixos flake check. I'll check back later."


def codex(message, active=False, session="thread-a"):
    return {"session_id": session, "turn_id": "turn-1", "transcript_path": None,
            "cwd": "/work/repo", "hook_event_name": "Stop", "model": "gpt-5",
            "permission_mode": "default", "stop_hook_active": active,
            "last_assistant_message": message}


def claude(message, active=False, session="session-b"):
    return {"session_id": session, "transcript_path": "/x/session-b.jsonl", "cwd": "/work/repo",
            "hook_event_name": "Stop", "permission_mode": "default", "stop_hook_active": active,
            "last_assistant_message": message, "background_tasks": [], "prompt_id": "p-1"}


def hook(payload, state_dir, now=NOW):
    raw = payload if isinstance(payload, str) else json.dumps(payload)
    out = io.StringIO()
    assert cw.guard(io.StringIO(raw), out, now=now, state_dir=state_dir) == 0
    return json.loads(out.getvalue()) if out.getvalue() else None


def waiter(state_dir, wakes, **extra):
    state_dir.mkdir(parents=True, exist_ok=True)
    data = {"key": "k", "target": "forgejo:o/r pull request 7", "wakes": wakes,
            "pid": os.getpid(), "started": NOW - 60, "updated": NOW - 30, "runs": [],
            "outcome": None, **extra}
    (state_dir / f"{data['key']}.json").write_text(json.dumps(data))


@pytest.mark.parametrize("make,tool", [(codex, "codex"), (claude, "claude")])
def test_blocks_queued_behind_flake_check(tmp_path, make, tool):
    decision = hook(make(QUEUED), tmp_path / "state")
    assert decision["decision"] == "block"
    reason = decision["reason"]
    assert "agentops ci-wake" in reason and "--pr N" in reason and "--run ID" in reason
    if tool == "codex":
        assert "--wake-codex thread-a" in reason and "escalation" in reason
    else:
        assert "run_in_background" in reason and "--wake-codex" not in reason


@pytest.mark.parametrize("make,wakes", [(codex, "codex:thread-a"), (claude, "claude:session-b")])
def test_allows_when_this_thread_has_a_live_waiter(tmp_path, make, wakes):
    waiter(tmp_path, wakes)
    assert hook(make(QUEUED), tmp_path) is None


def test_allows_when_claude_runs_a_waiter_in_the_background(tmp_path):
    payload = claude(QUEUED)
    payload["background_tasks"] = [
        {"id": "b1", "type": "shell", "status": "completed", "command": "agentops ci-wake --pr 3"},
        {"id": "b2", "type": "shell", "status": "running", "command": "npm test"}]
    assert hook(payload, tmp_path)["decision"] == "block"
    payload["background_tasks"].append(
        {"id": "b3", "type": "shell", "status": "running",
         "command": "agentops ci-wake --repo github:o/r --pr 7"})
    assert hook(payload, tmp_path) is None


@pytest.mark.parametrize("state", [
    {"wakes": "codex:another-thread"},          # wakes someone else
    {"wakes": "codex:thread-a", "outcome": "done"},
    {"wakes": "codex:thread-a", "updated": NOW - 7200},  # stopped recording
    {"wakes": "codex:thread-a", "pid": 2 ** 22 + 12345},  # process gone
    {"wakes": None},                            # a foreground waiter of no thread
])
def test_finished_dead_or_foreign_waiters_do_not_count(tmp_path, state):
    waiter(tmp_path, **state)
    assert hook(codex(QUEUED), tmp_path)["decision"] == "block"


@pytest.mark.parametrize("make", [codex, claude])
def test_allows_the_second_stop(tmp_path, make):
    assert hook(make(QUEUED, active=True), tmp_path) is None


@pytest.mark.parametrize("text", [
    "Done. All tests pass and the PR is open.",
    "CI passed on the pin PR; merged.",
    "No CI is pending; the branch is merged.",
    "CI was queued for two hours this morning, but it has passed now.",
    "The ci-wake guard now blocks a stop when CI is queued and no waiter runs.",
    "The release is waiting for your review.",
    "Running the tests locally now.",
    "```\nrun 2868 ci.yaml: queued since 06:11\n```\nSummary is above.",
    "Checks:\n- unit: passed\n- lint: passed\n\nNext steps:\n- Pending: your review",
    "CI status:\n- all green\n\nThe release notes are pending your review.",
    "",
])
def test_allows_unrelated_text(tmp_path, text):
    assert hook(codex(text), tmp_path) is None
    assert hook(claude(text), tmp_path) is None


@pytest.mark.parametrize("text", [
    "Waiting on CI for PR 12.",
    "Still waiting for its CI.",
    "Pushed the fix, waiting for CI.",
    "I'm still waiting on CI now.",
    "CI is in progress; I'll report when it's green.",
    "The CI run 2870 is still pending.",
    "CI on the pin branch hasn't finished yet.",
    "Looked at the PR once.\n\n**CI status: 4 passed, 2 pending, 0 failed.**",
])
def test_without_facts_blocks_statements_that_name_ci(tmp_path, text):
    assert hook(claude(text), tmp_path)["decision"] == "block"


# False alarms of the wording-only guard (reworded), and what it used to block that
# does not name CI.
@pytest.mark.parametrize("text", [
    "The update lane is waiting for its 21:30 check.",
    "Each of the two workers is waiting on a check of its own.",
    "The disk health check is still running.",
    "I will check the 30 pending entries.",
    "The checks are still running.",
    "The workflow is waiting for the runner.",
    "Run 2870 is pending.",
    "I'll merge when CI is running green.",
    "#389 is also waiting for CI.",
    "The other session has a release signed and waiting on CI.",
    "After the push I'll open the PR, wait for CI and land it.",
])
def test_without_facts_allows_words_that_do_not_name_ci(tmp_path, text):
    assert hook(claude(text), tmp_path) is None
    assert hook(codex(text), tmp_path) is None


@pytest.mark.parametrize("raw", [
    "", "not json", "[1, 2]", "null", '{"stop_hook_active": "yes"}',
    json.dumps({"session_id": 5, "last_assistant_message": QUEUED}),
    json.dumps({"session_id": "s", "last_assistant_message": None, "turn_id": "t"}),
    json.dumps({"last_assistant_message": QUEUED}),
])
def test_allows_malformed_input(tmp_path, raw):
    assert hook(raw, tmp_path) is None


def test_unreadable_state_lets_the_stop_through_or_blocks_cleanly(tmp_path):
    (tmp_path / "bad.json").write_text("{")
    (tmp_path / "list.json").write_text("[]")
    assert hook(codex(QUEUED), tmp_path)["decision"] == "block"


def test_internal_error_allows(tmp_path, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("broken")
    monkeypatch.setattr(cw, "says_ci_pending", boom)
    assert hook(codex(QUEUED), tmp_path) is None


def test_waiters_record_the_thread_they_wake():
    assert cw.wakes("t1", {"CLAUDE_CODE_SESSION_ID": "c1"}) == "codex:t1"
    assert cw.wakes(None, {"CLAUDE_CODE_SESSION_ID": "c1"}) == "claude:c1"
    assert cw.wakes(None, {}) is None


def test_hook_script_end_to_end(tmp_path):
    env = {"PATH": os.environ["PATH"], "XDG_RUNTIME_DIR": str(tmp_path)}
    script = ROOT / "hooks" / "ci-wake-guard.sh"

    def run(payload):
        proc = subprocess.run([str(script)], input=payload, text=True, capture_output=True,
                              env=env, timeout=10)
        assert proc.returncode == 0 and proc.stderr == ""
        return proc.stdout

    assert json.loads(run(json.dumps(codex(QUEUED))))["decision"] == "block"
    assert run(json.dumps(codex(QUEUED, active=True))) == ""
    assert run("{broken") == ""
    waiter(tmp_path / "agentops-ci-wake", "codex:thread-a", updated=NOW, started=NOW)
    # The script reads the real clock; a waiter updated "now" in test time is in the
    # future for it, which still counts as recent.
    assert run(json.dumps(codex(QUEUED))) == ""


# -- facts: what the transcript shows, what the forge answers ----------------

SHA = "a" * 40
MERGE = "b" * 40
PUSH = "cd /work/repo && git push -u origin fix/x 2>&1 | tail -3"
PUSHED = "To https://github.com/o/r.git\n * [new branch]      fix/x -> fix/x\n"


def entry(kind, block, at, **extra):
    when = datetime.fromtimestamp(at, timezone.utc).isoformat()
    return json.dumps({"type": kind, "timestamp": when, "cwd": "/work/repo",
                       "message": {"content": [block]}, **extra}, separators=(",", ":"))


def shell(command, output, at=NOW - 600, **extra):
    return [entry("assistant", {"type": "tool_use", "id": "t1", "name": "Bash",
                                "input": {"command": command}}, at, **extra),
            entry("user", {"type": "tool_result", "tool_use_id": "t1", "content": output}, at,
                  **extra)]


def session(tmp_path, lines, message="All done."):
    path = tmp_path / "t.jsonl"
    path.write_text("".join(f"{line}\n" for line in lines))
    return {**claude(message), "transcript_path": str(path)}


CREATE = shell("gh pr create --fill", "https://github.com/o/r/pull/12\n")


@pytest.fixture
def forge(monkeypatch):
    """API paths to answers; `asked` records them. Unlisted paths fail."""
    answers, asked = {}, []

    def fake(kind, slug, deadline):
        def read(path):
            asked.append(f"{kind}:{slug}/{path}")
            value = answers.get(path, cw.ReadError("no route"))
            if callable(value):
                value = value()
            if isinstance(value, Exception):
                raise value
            return value
        return cw.Forge(kind, slug, read)

    monkeypatch.setattr(cw, "guard_forge", fake)
    return SimpleNamespace(answers=answers, asked=asked)


OPENED = """{
  "outcome": "succeeded",
  "result": {
    "body": "Follows https://git.apps.kotona.app/o/other/pulls/3",
    "html_url": "https://git.apps.kotona.app/o/r/pulls/12",
    "number": 12
  }
}"""


@pytest.mark.parametrize("output", [OPENED, "https://git.apps.kotona.app/o/r/pulls/12\n"])
def test_a_pull_request_opened_through_the_broker(tmp_path, forge, output):
    forge.answers.update({"pulls/12": pull(), f"actions/runs?head_sha={SHA}&limit=50": runs("running")})
    lines = shell("credctl forge pr.create forgejo:o/r --head x --title t --body-file b.md", output)
    assert "agentops ci-wake --repo forgejo:o/r --pr 12" in hook(session(tmp_path, lines), tmp_path)["reason"]
    assert not any("other" in path for path in forge.asked)


def runs(*statuses):
    return {"workflow_runs": [{"id": i + 1, "status": "completed" if s == "success" else s,
                               "conclusion": "success" if s == "success" else None,
                               "path": f"w{i}.yml", "html_url": "u"}
                              for i, s in enumerate(statuses)]}


def pull(merged=False, state="open"):
    return {"state": state, "merged": merged, "head": {"sha": SHA}, "merge_commit_sha": MERGE}


def runs_of(sha):
    return f"actions/runs?head_sha={sha}&per_page=50"


@pytest.mark.parametrize("text", ["All done.", "", None, "The lanes wait on their checks."])
def test_a_queued_run_of_an_opened_pr_blocks_whatever_the_message_says(tmp_path, forge, text):
    forge.answers.update({"pulls/12": pull(), runs_of(SHA): runs("success", "queued")})
    reason = hook(session(tmp_path, CREATE, text), tmp_path / "state")["reason"]
    assert "github:o/r pull request 12: 1 run(s) pending" in reason
    assert "agentops ci-wake --repo github:o/r --pr 12" in reason and "OWNER" not in reason


def test_a_live_waiter_passes_without_asking_the_forge(tmp_path, forge):
    waiter(tmp_path / "state", "claude:session-b")
    assert hook(session(tmp_path, CREATE, QUEUED), tmp_path / "state") is None
    assert forge.asked == []


@pytest.mark.parametrize("task", [
    {"type": "subagent", "status": "running", "agent_type": "general-purpose"},
    {"type": "workflow", "status": "pending", "name": "review"},
    {"type": "shell", "status": "running", "command": "gh run watch 5 -R o/r"},
    {"type": "shell", "status": "running",
     "command": "until gh pr checks 7 --repo o/r; do sleep 30; done"},
    {"type": "shell", "status": "running",
     "command": "while :; do gh pr view 7 --json state; sleep 60; done"},
    {"type": "monitor", "status": "running",
     "command": 'curl -s "$B/repos/o/r/actions/runs?head_sha=$sha"'},
    {"type": "shell", "status": "running", "command": "curl -s $B/repos/o/r/actions/tasks"},
    {"type": "shell", "status": "running", "command": "fj -H host pr status o/r#7"},
    {"type": "shell", "status": "running", "command": 'curl -s "$B/commits/${sha}/status"'},
    {"type": "shell", "status": "running",
     "command": "until credctl forge pr.show forgejo:o/r --number 7 | grep success; do sleep 60; done"},
    {"type": "shell", "status": "running", "command": "watch credctl forge actions.runs forgejo:o/r"},
])
def test_work_that_will_wake_the_session_passes(tmp_path, forge, task):
    payload = session(tmp_path, CREATE, QUEUED)
    payload["background_tasks"] = [{"id": "b", **task}]
    assert hook(payload, tmp_path) is None
    assert forge.asked == []


@pytest.mark.parametrize("task", [
    {"type": "shell", "status": "running", "command": "npm run dev"},
    {"type": "monitor", "status": "running", "command": "while :; do df -h /; sleep 60; done"},
    {"type": "shell", "status": "completed", "command": "gh run watch 5"},
    {"type": "subagent", "status": "completed"},
])
def test_other_background_work_does_not_pass(tmp_path, forge, task):
    forge.answers.update({"pulls/12": pull(), runs_of(SHA): runs("queued")})
    payload = session(tmp_path, CREATE)
    payload["background_tasks"] = [{"id": "b", **task}]
    assert hook(payload, tmp_path / "state")["decision"] == "block"


def test_finished_runs_pass_even_when_the_message_says_queued(tmp_path, forge):
    forge.answers.update({"pulls/12": pull(), runs_of(SHA): runs("success")})
    assert hook(session(tmp_path, CREATE, QUEUED), tmp_path) is None
    assert forge.asked


def test_a_pushed_branch_is_resolved_by_the_forge(tmp_path, forge):
    forge.answers.update({"commits/fix/x": {"sha": SHA}, runs_of(SHA): runs("in_progress")})
    reason = hook(session(tmp_path, shell(PUSH, PUSHED)), tmp_path)["reason"]
    assert f"agentops ci-wake --repo github:o/r --sha {SHA}" in reason


def test_a_merge_commit_blocks_only_when_the_message_says_it_waits(tmp_path, forge):
    forge.answers.update({"pulls/7": pull(merged=True, state="closed"),
                          runs_of(MERGE): runs("queued")})
    merge = shell("gh pr merge 7 --repo o/r --squash", "")
    assert hook(session(tmp_path, merge), tmp_path) is None
    assert f"--sha {MERGE}" in hook(session(tmp_path, merge, QUEUED), tmp_path)["reason"]


@pytest.mark.parametrize("branch", ["main", "master"])
def test_the_default_branch_blocks_only_when_the_message_says_it_waits(tmp_path, forge, branch):
    forge.answers.update({f"commits/{branch}": {"sha": SHA}, runs_of(SHA): runs("queued")})
    push = shell("git push", f"To https://github.com/o/r.git\n * [new branch] x -> {branch}\n")
    assert hook(session(tmp_path, push), tmp_path) is None
    assert hook(session(tmp_path, push, QUEUED), tmp_path)["decision"] == "block"


def test_a_branch_landed_on_main_by_fast_forward_is_quiet(tmp_path, forge):
    forge.answers.update({"commits/fix/x": {"sha": SHA}, "commits/main": {"sha": SHA},
                          runs_of(SHA): runs("queued")})
    landed = shell("git push origin fix/x main",
                   "To https://github.com/o/r.git\n * [new branch] fix/x -> fix/x\n"
                   " * [new branch] main -> main\n")
    assert hook(session(tmp_path, landed), tmp_path) is None


def rollout(path, command, output):
    when = datetime.fromtimestamp(NOW - 600, timezone.utc).isoformat()
    source = f"text(await tools.exec_command({{cmd:{json.dumps(command)},workdir:'/work/repo'}}))"
    nested = "Output:\n" + json.dumps({"output": output})
    path.write_text("".join(
        json.dumps({"timestamp": when, "type": "response_item", "payload": item}) + "\n"
        for item in ({"type": "custom_tool_call", "call_id": "c1", "name": "exec",
                      "input": source},
                     {"type": "custom_tool_call_output", "call_id": "c1",
                      "output": [{"type": "input_text", "text": nested}]})))


def test_a_forgejo_push_in_a_codex_rollout(tmp_path, forge):
    forge.answers.update({
        "git/commits/abcdef12": {"sha": SHA},
        f"actions/runs?head_sha={SHA}&limit=50":
            {"workflow_runs": [{"id": 1, "status": "waiting", "workflow_id": "ci.yaml"}]}})
    path = tmp_path / "rollout.jsonl"
    rollout(path, "git push", "To ssh://git@forgejo-ssh.apps.kotona.app:2222/o/r.git\n"
                              "   1111111..abcdef12  main -> main\n")
    payload = {**codex(QUEUED), "transcript_path": str(path)}
    reason = hook(payload, tmp_path / "state")["reason"]
    assert f"--repo forgejo:o/r --sha {SHA} --wake-codex thread-a" in reason


def test_the_codex_session_file_is_found_without_a_path(tmp_path, forge, monkeypatch):
    sid = "00000000-1111-2222-3333-444444444444"
    day = tmp_path / "sessions" / "2027" / "01" / "01"
    day.mkdir(parents=True)
    rollout(day / f"rollout-x-{sid}.jsonl", "gh pr create --fill",
            "https://github.com/o/r/pull/12\n")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    forge.answers.update({"pulls/12": pull(), runs_of(SHA): runs("queued")})
    assert hook(codex("Done.", session=sid), tmp_path / "state")["decision"] == "block"


@pytest.mark.parametrize("lines", [
    shell("gh pr create --fill", "https://github.com/o/r/pull/12", at=NOW - 8 * 3600),
    shell("gh pr view 12 --repo o/r", "https://github.com/o/r/pull/12"),
    shell("git log --oneline", PUSHED),
    shell("git push --dry-run", PUSHED),
    shell("git push /srv/mirror main", "To /srv/mirror\n   1111111..2222222  main -> main"),
    shell("gh pr create --fill", "https://github.com/o/r/pull/12", isSidechain=True),
    shell("cat > note <<'EOF'\ngit push\nEOF", PUSHED),
])
def test_no_lookup_when_the_session_touched_no_forge(tmp_path, forge, lines):
    assert hook(session(tmp_path, lines), tmp_path) is None
    assert forge.asked == []


@pytest.mark.parametrize("message,blocks", [(QUEUED, True),
                                            ("The lane check is running.", False)])
def test_a_forge_that_does_not_answer_leaves_the_words(tmp_path, forge, monkeypatch,
                                                      message, blocks):
    monkeypatch.setattr(cw, "BUDGET", 0.2)
    forge.answers["pulls/12"] = lambda: time.sleep(2)
    started = time.monotonic()
    decision = hook(session(tmp_path, CREATE, message), tmp_path)
    assert time.monotonic() - started < 1.5
    assert (decision is not None) is blocks
    if blocks:
        assert "--pr N" in decision["reason"]


def test_a_fresh_push_without_a_run_is_not_known_to_be_finished(tmp_path, forge):
    forge.answers.update({"pulls/12": pull(), runs_of(SHA): runs()})
    fresh = shell("gh pr create --fill", "https://github.com/o/r/pull/12", at=NOW - 5)
    assert hook(session(tmp_path, fresh, QUEUED), tmp_path)["decision"] == "block"
    assert hook(session(tmp_path, CREATE, QUEUED), tmp_path) is None


@pytest.mark.parametrize("junk", [
    b"", b"\x00\xff push\n", b'{"type":"tool_use" push\n[1]\n',
    b'{"message":{"content":[{"type":"tool_use","push":1}]}}\n'])
def test_malformed_transcripts_pass(tmp_path, forge, junk):
    path = tmp_path / "t.jsonl"
    path.write_bytes(junk)
    assert hook({**claude("All done."), "transcript_path": str(path)}, tmp_path) is None
    assert forge.asked == []


def test_a_timed_out_tool_leaves_nothing_holding_the_hook():
    started = time.monotonic()
    with pytest.raises(cw.ReadError):
        cw._run_tool(["bash", "-c", "sleep 30; true"], timeout=0.2)
    assert time.monotonic() - started < 5


def test_a_quiet_push_is_read_from_the_checkout(tmp_path):
    def git(*args):
        return subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c",
                               "user.email=t@example.invalid", *args], check=True, text=True,
                              capture_output=True).stdout.strip()

    git("init", "-q", "-b", "main")
    git("commit", "-q", "--allow-empty", "-m", "x")
    git("remote", "add", "origin", "git@github.com:o/r.git")
    sha = git("rev-parse", "HEAD")
    git("update-ref", "refs/remotes/origin/main", sha)
    for command in ("git push -q origin main", "git push https://github.com/o/r.git HEAD:main"):
        found = cw.targets_of(command, str(tmp_path), "", False, NOW)
        assert [(t.slug, t.ref) for t in found] == [("o/r", sha)], command
    assert cw.targets_of("git push", str(tmp_path), "error: failed to push", False, NOW) == []


def test_the_same_runs_are_named_to_a_session_only_once(tmp_path, forge):
    forge.answers.update({"pulls/12": pull(), runs_of(SHA): runs("queued")})
    payload, state = session(tmp_path, CREATE), tmp_path / "state"
    assert hook(payload, state)["decision"] == "block"
    assert hook(payload, state) is None
    assert hook({**payload, "session_id": "another"}, state)["decision"] == "block"
    forge.answers[runs_of(SHA)] = runs("queued", "queued")  # a new run started
    assert hook(payload, state)["decision"] == "block"


@pytest.mark.parametrize("command,slugs", [
    ('R=o/r; gh pr merge 7 -R $R --merge --subject "Merge 7" | tail -2', ["o/r"]),
    ("credctl exec repo.read --repository forgejo:o/other -- true\n"
     'gh pr merge 7 --subject "a b" --repo "o/r"', ["o/r"]),
    ('gh pr merge 7 -R "$UNSET" --merge', []),
    ("credctl merge --repository forgejo:o/r --pr 7 --head-sha " + "1a" * 20, ["o/r"]),
])
def test_a_merge_is_not_attributed_to_a_guessed_repository(command, slugs):
    assert [t.slug for t in cw.targets_of(command, "/nonexistent", "", False, NOW)] == slugs


# -- time limits -------------------------------------------------------------

@pytest.mark.parametrize("command,output,message", [
    (" ".join(f'V{i}="x"' for i in range(28)) + " ./deploy push", "", "Done."),
    ("git" + " -c" * 40 + " ; echo push", "", "Done."),
    ("git" + " --a" * 40 + " ; echo push", "", "Done."),
    ("git push", " " * 30000, "Done."),
    ("ls", "", "CI" + " " * 7990 + "x"),
    ("ls", "", "no" + " " * 7990 + "CI is queued"),
])
def test_long_inputs_are_decided_quickly(tmp_path, forge, command, output, message):
    started = time.monotonic()
    hook(session(tmp_path, shell(command, output), message), tmp_path / "state")
    assert time.monotonic() - started < 1


def fake_tool(directory, name, body):
    directory.mkdir(exist_ok=True)
    path = directory / name
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)


def environment(tmp_path, marker):
    return {"PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "XDG_RUNTIME_DIR": str(tmp_path),
            "GUARD_TEST": marker}


def survivors(marker, within=2.0):
    """Processes still running with `marker` in their environment, after `within` seconds."""
    deadline = time.monotonic() + within
    while True:
        found = []
        for entry in Path("/proc").iterdir():
            try:
                if entry.name.isdigit() and f"GUARD_TEST={marker}".encode() in \
                        (entry / "environ").read_bytes().split(b"\0"):
                    found.append(int(entry.name))
            except OSError:
                continue
        if not found or time.monotonic() > deadline:
            return found
        time.sleep(0.05)


HOOK_SCRIPT = ROOT / "hooks" / "ci-wake-guard.sh"


@pytest.mark.parametrize("kill_wrapper", [False, True])
def test_the_hook_ends_although_its_input_never_does(tmp_path, kill_wrapper):
    marker = f"{tmp_path.name}-{kill_wrapper}"
    started = time.monotonic()
    proc = subprocess.Popen([str(HOOK_SCRIPT)], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, env=environment(tmp_path, marker))
    try:
        if kill_wrapper:
            time.sleep(1)
            proc.kill()  # the bash wrapper only
            proc.wait(timeout=5)
            assert survivors(marker, within=6) == []
        else:
            assert proc.wait(timeout=15) == 0
            assert survivors(marker) == []
        assert time.monotonic() - started < 9
    finally:
        proc.stdin.close()


def test_nothing_the_hook_started_outlives_it(tmp_path):
    # A git and a gh that hang, each with a child of its own.
    for name in ("git", "gh"):
        fake_tool(tmp_path / "bin", name, "sleep 300 &\nwait")
    now = time.time()
    calls = shell("cd /r && git push", "", at=now - 600) \
        + shell("gh pr create --fill", "https://github.com/o/r/pull/12", at=now - 600)
    payload = {**session(tmp_path, calls), "background_tasks": []}
    marker = tmp_path.name
    started = time.monotonic()
    proc = subprocess.run([str(HOOK_SCRIPT)], input=json.dumps(payload), text=True,
                          capture_output=True, env=environment(tmp_path, marker), timeout=15)
    assert proc.returncode == 0 and proc.stdout == "" and time.monotonic() - started < 6
    assert survivors(marker) == []


def test_work_that_never_returns_is_killed_with_its_children(tmp_path):
    marker = tmp_path.name
    script = ("import subprocess, sys, time; sys.path.insert(0, sys.argv[1]); import ci_wake as cw\n"
              "def work():\n"
              "    subprocess.Popen(['sleep', '300'])\n"
              "    while True: time.sleep(1)\n"
              "sys.exit(cw.supervised(work, limit=0.5))")
    proc = subprocess.run([sys.executable, "-c", script, str(ROOT / "scripts")], timeout=15,
                          env=environment(tmp_path, marker))
    assert proc.returncode == 0
    assert survivors(marker) == []


def test_a_timed_out_tool_takes_its_grandchildren_with_it(tmp_path):
    pidfile = tmp_path / "pid"
    with pytest.raises(cw.ReadError):
        cw._run_tool(["bash", "-c", f"sleep 300 & echo $! > {pidfile}; wait"], timeout=0.5)
    pid = int(pidfile.read_text())

    def running():
        try:  # gone, or a zombie waiting to be reaped
            return "zombie" not in Path(f"/proc/{pid}/status").read_text()
        except OSError:
            return False

    deadline = time.monotonic() + 2
    while running() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not running()


# -- names, hosts, records ----------------------------------------------------

def test_a_session_id_cannot_leave_the_state_directory(tmp_path, forge):
    forge.answers.update({"pulls/12": pull(), runs_of(SHA): runs("queued")})
    state = tmp_path / "a" / "state"
    payload = {**session(tmp_path, CREATE), "session_id": "x/../../escaped"}
    assert hook(payload, state)["decision"] == "block"
    assert [p.parent for p in tmp_path.rglob("*.seen")] == [state]
    assert hook(payload, state) is None


@pytest.mark.parametrize("url", [
    "git@gitlab.com:o/r.git", "https://example.com/o/r", "ssh://git@forgejo.example.com/o/r.git",
    "https://github.com.example.com/o/r", "/srv/o/r",
])
def test_other_hosts_are_not_a_forge(url):
    assert cw.forge_of(url) is None


def test_a_closed_unmerged_pr_is_not_waited_for(tmp_path, forge):
    forge.answers.update({"pulls/12": pull(state="closed"), runs_of(SHA): runs("queued")})
    assert hook(session(tmp_path, CREATE), tmp_path / "state") is None
    assert not any("actions/runs" in path for path in forge.asked)


def test_old_records_are_removed_when_one_is_written(tmp_path, forge):
    forge.answers.update({"pulls/12": pull(), runs_of(SHA): runs("queued")})
    state = tmp_path / "state"
    state.mkdir()
    for name, age in (("guard-old.seen", 5 * 86400), ("guard-recent.seen", 3600)):
        (state / name).write_text("x")
        os.utime(state / name, (time.time() - age,) * 2)
    assert hook(session(tmp_path, CREATE), state)["decision"] == "block"
    assert sorted(p.name for p in state.glob("*.seen")) == ["guard-recent.seen",
                                                           "guard-session-b.seen"]
