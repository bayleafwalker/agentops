from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "successor_shell.py"
sys.path.insert(0, str(SCRIPT.parent))
import successor_shell as shell  # noqa: E402

RUN = "run_" + "A" * 26
CONTEXT = f"sprintctl run context --run-id {RUN}"
NOTE = f'sprintctl run note --run-id {RUN} --note "one short note" --idempotency-key inbox.msg_A.note'


@pytest.fixture()
def call(tmp_path):
    """Run the shell with a sprintctl that is itself a bash script, as the packaged one is."""
    tools = tmp_path / "bin"
    tools.mkdir()
    program = tools / "sprintctl"
    program.write_text(f'#!/usr/bin/env bash\nexec {sys.executable} -c "import json,os,sys;'
                       'print(json.dumps([sys.argv[1:], dict(os.environ)]))" "$@"\n')
    program.chmod(0o755)

    def run(command, **env):
        return subprocess.run(
            [sys.executable, "-I", str(SCRIPT), "-c", command], cwd=tmp_path, capture_output=True, text=True,
            env={"PATH": f"{tools}:{os.environ['PATH']}", "HOME": str(tmp_path), "SPRINTCTL_BACKEND": "served", **env})
    return run


@pytest.mark.parametrize(("command", "arguments"), [
    (CONTEXT, ["run", "context", f"--run-id={RUN}"]),
    (CONTEXT + " --limit 5\n", ["run", "context", f"--run-id={RUN}", "--limit=5"]),
    (NOTE, ["run", "note", f"--run-id={RUN}", "--note=one short note", "--idempotency-key=inbox.msg_A.note"]),
    (NOTE.replace("one short note", "a * b? it's --run-id"),
     ["run", "note", f"--run-id={RUN}", "--note=a * b? it's --run-id", "--idempotency-key=inbox.msg_A.note"]),
])
def test_the_two_commands_run_with_literal_arguments(call, command, arguments):
    result = call(command)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)[0] == arguments


def test_the_command_environment_is_a_fixed_list(call):
    result = call(CONTEXT, OPENCODE_SERVER_PASSWORD="synthetic", BASH_ENV="$(touch planted)", PYTHONPATH="/x",
                  SPRINTCTL_VUORO_PROFILE="/other", LD_PRELOAD="")
    env = json.loads(result.stdout)[1]
    assert env["SPRINTCTL_BACKEND"] == "served"
    assert not {"OPENCODE_SERVER_PASSWORD", "BASH_ENV", "PYTHONPATH", "SPRINTCTL_VUORO_PROFILE", "LD_PRELOAD"} & set(env)


@pytest.mark.parametrize("command", [
    "", "id", "sprintctl", "sprintctl run", "sprintctl run list", "sprintctl item list", "/bin/sprintctl run context",
    f"export BASH_ENV='$(touch planted)'\n{CONTEXT}", f"BASH_ENV='$(touch planted)' {CONTEXT}",
    f"export X=$(<secret)\n{CONTEXT}", f"declare -x BASH_ENV=planted\n{CONTEXT}",
    f"{CONTEXT}; touch planted", f"{CONTEXT};touch planted", f"{CONTEXT} && touch planted", f"{CONTEXT} | tee planted",
    f"{CONTEXT}\ntouch planted", f"{CONTEXT} > planted", f"{CONTEXT}>planted", f"{CONTEXT} &", f"({CONTEXT})",
    f"{CONTEXT} --run-id {RUN}", f"{CONTEXT} --help", f"{CONTEXT} extra", f"{CONTEXT} --limit $(id)",
    f"sprintctl run context --run-id $(id)", f"sprintctl --repo-id other run context --run-id {RUN}",
    f"sprintctl run context --run-id '{RUN}\n'", "sprintctl run context", "sprintctl run context --run-id",
    f'sprintctl run note --run-id {RUN} --note "x"', NOTE.replace("inbox.msg_A.note", "'a b c d e f'"),
    f"{CONTEXT} 'unclosed", f"# {CONTEXT}",
])
def test_everything_else_is_refused_without_running(call, tmp_path, command):
    result = call(command)
    assert result.returncode == 126 and result.stdout == "" and "refused" in result.stderr
    assert not (tmp_path / "planted").exists()


def test_substitutions_in_a_note_stay_text(call, tmp_path):
    result = call(NOTE.replace("one short note", "$(touch planted) `touch planted` $HOME"))
    assert json.loads(result.stdout)[0][3] == "--note=$(touch planted) `touch planted` $HOME"
    assert not (tmp_path / "planted").exists()


@pytest.mark.parametrize("argv", [[], ["-c"], ["-lc", CONTEXT], ["-c", CONTEXT, "extra"], ["-i"]])
def test_other_ways_to_start_it_are_refused(argv, capsys):
    assert shell.main(argv) == 126


def test_help_explains_it_without_running_anything(capsys):
    assert shell.main(["--help"]) == 0
    assert "-c COMMAND" in capsys.readouterr().out


def test_a_unit_can_use_the_file_as_its_shell():
    # OpenCode spawns the configured shell itself; without the mode nothing runs.
    assert os.access(SCRIPT, os.X_OK)
