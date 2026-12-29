"""The way out of the withdrawn `agentops undo`: its hook entries leave the settings, nothing else does."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import undo  # noqa: E402
from turn_undo import switch  # noqa: E402

MINE = {"hooks": [{"type": "command", "command": "mine"}]}
BEFORE = json.dumps({"model": "é", "hooks": {"Stop": [MINE], "PreToolUse": [MINE, MINE]}, "z": 1}, indent=2, ensure_ascii=False)


@pytest.fixture
def files(tmp_path, monkeypatch):
    for name in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "XDG_STATE_HOME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    found = [tmp_path / ".claude/settings.json", tmp_path / ".codex/hooks.json"]
    for file, tool in zip(found, ("claude", "codex")):
        file.parent.mkdir()
        file.write_text(switch.switched_on(BEFORE, switch.entries(Path("/garden/agentops"), switch.TOOLS[tool][4])))
        assert "turn_undo" in file.read_text()
    return found


def test_off_takes_out_only_the_old_entries(files, monkeypatch, capsys):
    from operator_todo import screen
    monkeypatch.setattr(screen, "agent_session", lambda: "")
    monkeypatch.setattr(screen, "is_terminal", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _="": "y")
    assert undo.main(["switch", "off"]) == 0 and [f.read_text() for f in files] == [BEFORE] * 2
    assert undo.main(["switch", "off"]) == 0 and "already off" in capsys.readouterr().out


def test_off_needs_a_person_and_a_dry_run_changes_nothing(files):
    before = [f.read_bytes() for f in files]
    for extra, status in ((["--dry-run"], 0), ([], 1)):
        done = subprocess.run([sys.executable, str(SCRIPTS / "undo.py"), "switch", "off", *extra], capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, env={"PATH": os.environ["PATH"], "HOME": os.environ["HOME"]})
        assert done.returncode == status, done.stderr
    assert [f.read_bytes() for f in files] == before


def test_entries_left_in_the_settings_do_nothing(tmp_path):
    command = switch.entries(SCRIPTS.parent, switch.TOOLS["claude"][4])["Stop"]["hooks"][0]["command"]
    done = subprocess.run(["sh", "-c", command], input="{}", capture_output=True, text=True, cwd=tmp_path)
    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")
