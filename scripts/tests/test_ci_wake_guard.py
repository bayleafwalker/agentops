"""`agentops ci-wake guard`: the Stop hook that blocks a turn ending on pending CI once.

Payloads are synthetic and follow the native Stop hook input of each tool: Codex 0.175
(`turn_id`, nullable `last_assistant_message`) and Claude Code 2.1.34x (no `turn_id`)."""
import io
import json
import os
import subprocess
import sys
from pathlib import Path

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
    "The checks are still running.",
    "Forgejo run 2870 is pending.",
    "The flake-check hasn't finished yet",
    "CI is in progress; I'll report when it's green.",
    "Merged the fix. The publish run is yet to start because the runner is busy.",
    "Looked at the PR once.\n\n**CI status: 4 passed, 2 pending, 0 failed.**\n\n"
    "- Pending: `unit`, `lint`",
    "**CI status:**\n\n- Pending: `unit`, `lint`\n- Passed: `docs`",
    "PR 12 checks:\n1. unit: queued\n2. lint: passed",
])
def test_blocks_other_pending_phrasings(tmp_path, text):
    assert hook(claude(text), tmp_path)["decision"] == "block"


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
