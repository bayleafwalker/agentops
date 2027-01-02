"""`agentops provider` against a note in a temporary folder."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1]))
import provider  # noqa: E402


@pytest.fixture(autouse=True)
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))


def run(capsys, *argv):
    code = provider.main(list(argv))
    return code, capsys.readouterr().out


def test_out_and_back(capsys):
    assert run(capsys) == (0, "No provider is marked as out of usage.\n")
    code, text = run(capsys, "out", "codex")
    assert code == 0 and "Use claude. Take models from the `anthropic` branch" in text
    assert run(capsys) == (0, text)
    assert run(capsys, "back", "codex") == (0, "No provider is marked as out of usage.\n")
    assert run(capsys, "back", "codex")[0] == 0


def test_returns_by_itself(capsys):
    assert "until 2999-01-09 00:00. Use codex." in run(capsys, "out", "claude", "--until", "2999-01-09")[1]
    note = json.loads(provider.path().read_text())
    note["claude"]["until"] = "2020-01-01T00:00:00+00:00"
    provider.path().write_text(json.dumps(note))
    assert provider.out_now() == {}
    run(capsys, "out", "codex")  # Claude is usable again, so it can stand in
    assert set(json.loads(provider.path().read_text())) == {"codex"}


def test_a_replacement_that_is_out_too(capsys):
    run(capsys, "out", "codex")
    with pytest.raises(SystemExit):
        provider.main(["out", "claude"])
    assert set(provider.out_now()) == {"codex"}
    text = run(capsys, "out", "claude", "--use", "kimi")[1]
    assert text.count("Use kimi.") == 2


@pytest.mark.parametrize("argv", [["out", "codex", "--use", "codex"], ["out", "codex", "--until", "2020-01-01"],
                                  ["out", "codex", "--until", "soon"], ["out", "gemini"]])
def test_refused(argv):
    with pytest.raises(SystemExit) as stop:
        provider.main(argv)
    assert stop.value.code == 2 and not provider.path().exists()


@pytest.mark.parametrize("text", ["[", "[]", '{"codex": {}}', '{"codex": {"use": "claude", "until": "x"}}'])
def test_an_unreadable_note_is_not_taken_for_nobody_out(capsys, text):
    provider.path().parent.mkdir(parents=True)
    provider.path().write_text(text)
    assert provider.main([]) == 2
    assert "cannot read" in capsys.readouterr().err
