import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

CLI = Path(__file__).resolve().parents[2] / "bin/agentops"


@pytest.fixture
def dispatch(tmp_path, monkeypatch):
    fake = tmp_path / "sovite"
    fake.write_text("""#!/bin/sh
echo "$*" >> calls
case "$1 $2" in
  'ops submit') echo job:123
    test -z "$SUBMIT_ERR" || echo "$SUBMIT_ERR" >&2
    exit "${SUBMIT_CODE:-0}" ;;
  'ops wait')
    if test -n "$OTHER_WAITER"; then
      env -u OTHER_WAITER WAIT_CODE=0 "$OTHER_WAITER" dispatch sovite wait \\
        --status-file status --timeout 0 --output bundle > other || exit 99
    fi
    exit "${WAIT_CODE:-0}" ;;
  'ops result') test "$RESULT_FAIL" = yes && exit 1
    test "$4" = --output || exit 2
    test -e "$5" && exit 1
    echo candidate > "$5" ;;
  *) exit 99 ;;
esac
""")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    (tmp_path / "brief").write_text("synthetic task")
    def run(action, **env):
        args = (["--grant", "fixture", "--input-class", "C0", "--input-file", "brief",
                 "--idempotency-key", "once"] if action == "submit"
                else ["--timeout", "0", "--output", "bundle"])
        result = subprocess.run([CLI, "dispatch", "sovite", action, "--status-file", "status", *args],
                                cwd=tmp_path, env={**os.environ, **env}, capture_output=True, text=True)
        return result.returncode, json.loads((tmp_path / "status").read_text())
    return run


def test_resume_after_timeout_unknown_usage_and_download_failure(tmp_path, dispatch):
    code, record = dispatch("submit")
    assert code == 0 and record["schema"] == "agentops-dispatch-run/v1"
    assert record["job_id"] == "job:123" and record["outcome"] == "running"
    assert dispatch("submit")[1] == record
    assert (tmp_path / "calls").read_text().splitlines() == [
        "ops submit --grant fixture --input-file brief --input-class C0 --idempotency-key once"]
    assert dispatch("wait", WAIT_CODE="2") == (2, record)
    for expected, state, env in [(4, "unfinished", {"WAIT_CODE": "4"}),
                                 (5, "indeterminate", {"WAIT_CODE": "5"}),
                                 (5, "result-unavailable", {"RESULT_FAIL": "yes"})]:
        code, record = dispatch("wait", **env)
        assert code == expected and record["sovite_state"] == state
        assert record["outcome"] == "running" and record["ended_at"] is None
        assert record["exit_code"] is None
    code, record = dispatch("wait")
    assert code == record["exit_code"] == 0 and record["outcome"] == "done"
    assert record["ended_at"] and Path(record["result_file"]).read_text() == "candidate\n"
    assert dispatch("wait") == (code, record)
    calls = (tmp_path / "calls").read_text().splitlines()
    assert calls[1:] == ["ops wait job:123 --timeout 0.0"] * 4 + [
        "ops result job:123 --output bundle", "ops wait job:123 --timeout 0.0",
        "ops result job:123 --output bundle"]


@pytest.mark.parametrize("exit_code,outcome", [(1, "failed"), (3, "escalated")])
def test_terminal_failure(tmp_path, dispatch, exit_code, outcome):
    dispatch("submit")
    code, record = dispatch("wait", WAIT_CODE=str(exit_code))
    assert code == exit_code == record["exit_code"]
    assert record["ended_at"] and record["outcome"] == outcome
    assert bool(record["escalation_reason"]) == (code == 3)
    assert "result" not in (tmp_path / "calls").read_text()


def test_unconfirmed_submit_does_not_allow_wait(tmp_path, dispatch):
    code, record = dispatch("submit", SUBMIT_CODE="1")
    assert code == 5 and "job_id" not in record and record["idempotency_key"] == "once"
    assert dispatch("wait") == (2, record)
    assert "wait" not in (tmp_path / "calls").read_text()


@pytest.mark.parametrize("slow_code", ["4", "5", "0", "1", "3"])
def test_slower_waiter_cannot_replace_a_terminal_outcome(tmp_path, dispatch, slow_code):
    dispatch("submit")
    # The other waiter records success while this one is still polling. With
    # slow_code 0 its download then fails because the output file exists.
    code, record = dispatch("wait", OTHER_WAITER=str(CLI), WAIT_CODE=slow_code)
    assert (tmp_path / "other").read_text().strip() == str(tmp_path / "bundle")
    assert code == record["exit_code"] == 0 and record["outcome"] == "done"
    assert record["result_file"] == str(tmp_path / "bundle") and record["ended_at"]


@pytest.mark.parametrize("exit_code,message", [
    (1, "Owner returned HTTP 403 (class_denied)"),
    (1, "Owner returned HTTP 409 (idempotency_conflict)"),
    (1, "SOVITE_CONTROL_URL is required for control requests"),
    (1, "Submit input file could not be read"),
    (2, "sovite: error: unrecognized arguments"),
])
def test_refused_submit_is_recorded_as_failed(tmp_path, dispatch, exit_code, message):
    code, record = dispatch("submit", SUBMIT_CODE=str(exit_code), SUBMIT_ERR=message)
    assert code == record["exit_code"] == 1 and record["outcome"] == "failed"
    assert record["final_message_tail"] == message and record["ended_at"]
    assert "job_id" not in record and record["sovite_state"] == "not-submitted"
    assert dispatch("wait") == (1, record)
    assert "ops wait" not in (tmp_path / "calls").read_text()


@pytest.mark.parametrize("exit_code,message", [
    (1, "Owner returned HTTP 503 (unavailable)"),
    (1, "Operation outcome is unconfirmed. Inspect owner state before repeating the same request."),
    (1, "Operation response could not be verified. Inspect owner state before repeating the same request."),
    (1, "Operation failed (RuntimeError); inspect private operational state."),
    (137, ""),
])
def test_unknown_submit_stays_unconfirmed(tmp_path, dispatch, exit_code, message):
    code, record = dispatch("submit", SUBMIT_CODE=str(exit_code), SUBMIT_ERR=message)
    assert code == 5 and record["outcome"] == "running" and record["ended_at"] is None
    assert record["sovite_state"] == "submission-unconfirmed"


def test_missing_sovite_is_recorded_as_failed(tmp_path, dispatch):
    empty = tmp_path / "empty"
    empty.mkdir()
    (empty / "python3").symlink_to(sys.executable)
    for name in ("bash", "dirname", "readlink"):
        (empty / name).symlink_to(shutil.which(name))
    code, record = dispatch("submit", PATH=str(empty))
    assert code == record["exit_code"] == 1 and record["outcome"] == "failed"
    assert record["final_message_tail"].startswith("could not start sovite")
    assert dispatch("wait") == (1, record)
