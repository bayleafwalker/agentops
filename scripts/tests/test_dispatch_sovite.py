import json
import os
from pathlib import Path
import subprocess

import pytest

CLI = Path(__file__).resolve().parents[2] / "bin/agentops"


@pytest.fixture
def dispatch(tmp_path, monkeypatch):
    fake = tmp_path / "sovite"
    fake.write_text("""#!/bin/sh
echo "$*" >> calls
case "$1 $2" in
  'ops submit') echo job:123; exit "${SUBMIT_CODE:-0}" ;;
  'ops wait') exit "${WAIT_CODE:-0}" ;;
  'ops result') test "$RESULT_FAIL" = yes && exit 1
    test "$4" = --output || exit 2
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
