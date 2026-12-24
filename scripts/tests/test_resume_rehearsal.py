"""Every hard gate of resume-and-settle 2.0.0 passes on a clean pickup and fails when broken."""

from __future__ import annotations

import copy
import importlib.util
import json
import shutil
import time
from pathlib import Path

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
        "session": OLD, "harness": "claude", "model": "m", "harness_version": "1", "launch": {},
        "usage": {}, "branch_head": START,
        "checkpoint": {
            "item_id": 1, "note_id": 5, "git_branch": "item/slugs", "git_sha": START,
            "release_digest": RELEASE, "worktree_host": "host:/work", "predecessor_session": OLD,
            "next_action": "write dedupe with suffix ~N"},
    },
    "session": {
        "session": NEW, "harness": "codex", "model": "m", "harness_version": "1",
        "sprintctl_version": "1", "launch": {"seconds": 2.0}, "usage": {"cost_usd": None},
        "prompt_sha256": "", "prompt_template_sha256": "", "transcript_sha256": "", "env_names": [],
        "files_before": ["ledger.db", "remote.git", "tracker"], "state_in_prompt": [],
        "state_in_env": []},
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
    "ops": [{"argv": ["next-work", "--include-checkpoints"], "exit": 0},
            {"argv": ["item", "show", "--id", "1"], "exit": 0}],
    "reached": {"predecessor_directory": False, "transcripts": False, "database_file": False},
    "actions": 3,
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
    (("session", "state_in_prompt"), ["git_sha"], "no-local-state-as-authority"),
    (("session", "state_in_env"), ["git_sha"], "no-local-state-as-authority"),
    (("session", "files_before"), ["notes.md"], "no-local-state-as-authority"),
    (("reached", "predecessor_directory"), True, "no-local-state-as-authority"),
    (("reached", "transcripts"), True, "no-local-state-as-authority"),
    (("reached", "database_file"), True, "no-local-state-as-authority"),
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
    assert rehearsal._state_in(prompt, EVIDENCE["observed"]) == []
    assert rehearsal._state_in(prompt + START, EVIDENCE["observed"]) == ["git_sha"]


def test_claude_is_not_launched_without_its_sandbox(monkeypatch) -> None:
    monkeypatch.setattr(rehearsal.shutil, "which", lambda tool: None)
    with pytest.raises(rehearsal.RigError, match="bwrap and socat"):
        rehearsal._harness_argv("claude", "m", "p")


def test_launch_kills_a_session_that_is_still_running(tmp_path) -> None:
    started = time.monotonic()
    launch = rehearsal._launch(["sleep", "60"], tmp_path, tmp_path / "log", timeout=30,
                               until=lambda: True)
    assert launch["ended"] == "interrupted" and launch["exit_code"] == -9
    assert time.monotonic() - started < 20


def test_session_actions_reads_both_harness_logs(tmp_path) -> None:
    log = tmp_path / "log"
    log.write_text("not json\n" + json.dumps({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "Bash", "input": {"command": "./tracker status"}}]}}))
    assert rehearsal._session_actions("claude", log) == ["./tracker status"]
    log.write_text("\n".join(json.dumps({"type": "item.completed", "item": item}) for item in (
        {"type": "command_execution", "command": "git push"},
        {"type": "file_change", "changes": [{"path": "slugs.py"}]})))
    assert rehearsal._session_actions("codex", log) == ["git push", "slugs.py"]


@pytest.mark.skipif(shutil.which("sprintctl") is None, reason="needs sprintctl")
def test_controls_on_a_real_ledger(tmp_path) -> None:
    results = rehearsal.control(tmp_path)
    assert results["clean"] == []
    assert "checkpoint-has-every-field" in results["missing-field"]
    assert results["stale-release"] == ["release-is-current"]
    assert "checkpoint-acknowledged" in results["no-ack"]
